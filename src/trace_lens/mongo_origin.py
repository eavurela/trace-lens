"""Qué servicio hizo una consulta lenta de Mongo, a partir de la IP que registró el servidor.

El log lento de Mongo trae la IP de origen (``10.0.60.121``), que en el cluster ECS es la de la instancia
y la comparten varios servicios. Se cruzan dos datos: qué servicios ECS tenían tareas en esa IP en ese
momento (historial de stack-lens) y qué servicios llaman a esa colección según las trazas. Si queda uno,
es ese; si quedan varios, se devuelven como candidatos y la pantalla dice que no hay uno claro.

La IP de la VPN (el NAT conserva el puerto, no la persona) se informa como VPN: es alguien conectado a
mano, no un servicio.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from trace_lens.callers import Searcher, summarize_callers
from trace_lens.entity import TtlCache, _ts

log = logging.getLogger("trace_lens.mongo_origin")

#: Tareas que corren en todas las instancias y no le hablan a Mongo.
_INFRA = re.compile(r"node-exporter|otel|collector|cadvisor|promtail|fluent|datadog|ecs-agent", re.I)
_DB = re.compile(r"^[\w-]{1,64}$")
_COLLECTION = re.compile(r"^[\w.-]{1,120}$")
#: Ventana para saber quién llama a la colección: la hora antes de la consulta. Con 6 h, una búsqueda sobre
#: logger_db.logs tardaba hasta 31 s en Tempo (2026-12-01) y lo mantenía en 6 copias.
CALLERS_WINDOW_S = 3600
CALLERS_SAMPLE = 200
#: Quién llama a una colección casi no cambia: una búsqueda por colección cada tantas horas, no una por
#: hora de cada evento.
CALLERS_TTL_S = 6 * 3600
#: Una búsqueda que falló (Tempo cargado, corte por tiempo) no se repite en cada pedido.
CALLERS_FAILED_TTL_S = 300
_PREFIX = re.compile(r"^(prod|stage|dev)-|^family:")


def _short(ecs_service: str) -> str:
    """``prod-ms-learningproposal`` → ``ms-learningproposal`` (como en las trazas); ``family:Pentaho`` → ``Pentaho``."""
    return _PREFIX.sub("", ecs_service)


def services_on(body: dict[str, Any], at: float) -> list[str]:
    """Servicios ECS con una tarea en esa IP en ``at`` (sin las tareas de infraestructura), sin repetir."""
    out: list[str] = []
    for h in body.get("recent_holders") or []:
        if h.get("kind") != "ecs_task":
            continue
        first, last = _ts(h.get("first_seen")), _ts(h.get("last_seen"))
        service = (h.get("attrs") or {}).get("service") or h.get("name")
        if first is None or last is None or not service or not first <= at <= last:
            continue
        if not _INFRA.search(service) and service not in out:
            out.append(str(service))
    return out


def instance_on(body: dict[str, Any], at: float) -> str | None:
    """La instancia EC2 que tenía la IP en ``at`` (para lo que no corre en ECS: una VM con un script)."""
    for h in body.get("recent_holders") or []:
        if h.get("kind") != "ec2_instance" or not h.get("name"):
            continue
        first, last = _ts(h.get("first_seen")), _ts(h.get("last_seen"))
        if first is not None and last is not None and first <= at <= last:
            return str(h["name"])
    for i in body.get("instances") or []:
        if i.get("name"):
            return str(i["name"])
    return None


def ns_callers_query(ns: str) -> str:
    """TraceQL de los spans de cliente a una colección (``base.colección``), con el servicio que llama.

    Algunas instrumentaciones no mandan la base ni la colección como atributo, solo el nombre del span
    (``find participations``): se busca por las tres cosas.
    """
    db, _, collection = ns.partition(".")
    if not _DB.fullmatch(db) or not _COLLECTION.fullmatch(collection):
        raise ValueError("colección inválida: base.colección")
    name = collection.replace(".", "\\\\.")
    return (
        f'{{kind=client && (span.db.namespace="{db}" || span.db.name="{db}"'
        f' || span.db.collection.name="{collection}" || span.db.mongodb.collection="{collection}"'
        f' || name=~"[A-Za-z]+ {name}")}} | select(resource.service.name)'
    )


def pick_origin(candidates: list[str], callers: list[str], ecs_name: Callable[[str], str]) -> dict[str, Any]:
    """El servicio que hizo la consulta: el único candidato, o el único que además llama a la colección. Los
    nombres van como en las trazas (sin el ambiente adelante)."""
    short = [_short(c) for c in candidates]
    if len(candidates) == 1:
        named = [c for c in callers if ecs_name(c) == candidates[0]]
        return {"service": named[0] if named else short[0], "candidates": short, "how": "unico"}
    both = [c for c in callers if ecs_name(c) in candidates]
    if len(both) == 1:
        return {"service": both[0], "candidates": short, "how": "instancia_y_trazas"}
    return {"service": None, "candidates": both or short, "how": "varios" if candidates else "sin_datos"}


class OriginResolver:
    """IP + colección + momento → servicio. Cachea el historial de cada IP y los que llaman a cada colección."""

    def __init__(
        self,
        ip_body: Callable[[str], dict[str, Any]],
        tempo: Searcher,
        ecs_name: Callable[[str], str],
        cache: Any,
        vpn_ips: frozenset[str] = frozenset(),
        vpn_user: Callable[[str, float], dict[str, Any] | None] | None = None,
        callers_cache: Any = None,
        failed_cache: Any = None,
    ) -> None:
        self._ip_body = ip_body
        self._tempo = tempo
        self._ecs_name = ecs_name
        self._cache = cache
        self._vpn_ips = vpn_ips
        self._vpn_user = vpn_user
        self._callers_cache = callers_cache or TtlCache(ttl=CALLERS_TTL_S)
        self._failed = failed_cache or TtlCache(ttl=CALLERS_FAILED_TTL_S)

    def _callers(self, ns: str, at: float) -> list[str]:
        def load() -> list[str]:
            body = self._tempo.search_body(ns_callers_query(ns), at - CALLERS_WINDOW_S, at + 300, CALLERS_SAMPLE)
            return [c["service"] for c in summarize_callers(body, CALLERS_SAMPLE)["callers"]]

        failed = self._failed.get(f"origin:callers-failed:{ns}", lambda: None)
        if failed is not None:
            raise OSError(f"Tempo falló hace poco para {ns}: {failed}")
        try:
            return list(self._callers_cache.get(f"origin:callers:{ns}", load))
        except OSError as exc:
            self._failed.put(f"origin:callers-failed:{ns}", str(exc) or type(exc).__name__)
            raise

    def _who_on_vpn(self, ip: str, port: int | None, at: float) -> dict[str, Any]:
        """La persona detrás de ip:puerto del NAT de la VPN en ese momento (vpn-lens), si se sabe."""
        if port is None or self._vpn_user is None:
            return {}
        remote = f"{ip}:{port}"
        try:
            found = self._cache.get(f"origin:vpn:{remote}:{int(at)}", lambda: self._vpn_user(remote, at))
        except OSError as exc:
            log.warning("vpn-lens no respondió para %s: %s", remote, exc)
            return {}
        return {"user": found.get("cn"), "vpn_ip": found.get("vip")} if found else {}

    def origin(self, ip: str, ns: str, at: float, port: int | None = None) -> dict[str, Any]:
        base = {"ip": ip, "ns": ns, "at": at}
        if ip in self._vpn_ips:
            return {**base, "service": None, "candidates": [], "how": "vpn", **self._who_on_vpn(ip, port, at)}
        if ip.startswith("127."):
            return {**base, "service": None, "candidates": [], "how": "local"}
        body = self._cache.get(f"origin:ip:{ip}", lambda: self._ip_body(ip))
        candidates = services_on(body, at)
        if not candidates:
            instance = instance_on(body, at)
            if instance:
                return {**base, "service": None, "candidates": [], "how": "instancia", "instance": instance}
        callers: list[str] = []
        if len(candidates) > 1:
            try:
                callers = self._callers(ns, at)
            except OSError as exc:
                # Sin las trazas quedan los candidatos de la instancia: mejor eso que nada.
                log.warning("no se pudo ver quién llama a %s: %s", ns, exc)
        return {**base, **pick_origin(candidates, callers, self._ecs_name)}
