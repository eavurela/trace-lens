"""Respuestas ya cocinadas sobre un servicio: lo que el agente lee en vez de pegarle a Tempo.

- ``anatomy``: dónde se va el tiempo de un endpoint ahora, ayer a esta hora y cómo vino en el día.
- ``brief``: un servicio entero en una respuesta: hallazgos abiertos, sus endpoints más pesados con su
  anatomía, de quién depende y quién lo llama (grafo de servicios) y los cambios de 24 h con su tipo.
Cada parte se arma por separado: si una fuente falla, esa parte dice el error y el resto sale igual.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any

from trace_lens.anatomy_store import AnatomyStore
from trace_lens.deps_graph import Query, service_dependencies
from trace_lens.detect import EndpointStats
from trace_lens.explain import NOT_A_CHANGE, Deploy, change_words
from trace_lens.store import Store

log = logging.getLogger("trace_lens.brief")
DAY = 86400
#: "Ayer a esta hora": la corrida de ayer más cercana, hasta esta distancia.
YESTERDAY_TOLERANCE = 2 * 3600
TOP_ENDPOINTS = 5

DeploySource = Callable[[str, float, float], list[Deploy]]
#: Un cuello que aparece en menos de esta parte de la muestra es ruido.
MIN_SINK_SHARE_OF_SAMPLE = 0.25
_IP = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_NUMBERED_HOST = re.compile(r"^([a-z-]*?)\d+(\.)")


def sink_group(target: str) -> str:
    """Nodos numerados de un mismo cluster (``node-3.x:8108``, ``node-5.x:8108``) cuentan como uno."""
    return _NUMBERED_HOST.sub(lambda m: f"{m.group(1)}*{m.group(2)}", target)


def _part(name: str, build: Callable[[], Any]) -> Any:
    try:
        return build()
    except Exception as exc:  # noqa: BLE001 - una fuente caída no tira el brief
        log.warning("brief: falló %s", name, exc_info=True)
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def compare_anatomy(now: dict[str, Any], before: dict[str, Any] | None) -> str:
    """Una frase con lo que cambió en la dependencia que más pesa, contra la corrida de ``before``."""
    if not before or not now.get("deps"):
        return ""
    top = now["deps"][0]
    old = next((d for d in before.get("deps") or [] if d["target"] == top["target"]), None)
    if old is None:
        return f"Ayer a esta hora {top['target']} no aparecía en la muestra lenta."
    diff = top["share_p50_pct"] - old["share_p50_pct"]
    if abs(diff) < 10:
        return f"Ayer a esta hora {top['target']} pesaba parecido ({old['share_p50_pct']} %)."
    return f"Ayer a esta hora {top['target']} pesaba el {old['share_p50_pct']} % (ahora {top['share_p50_pct']} %)."


class BriefService:
    def __init__(
        self,
        store: Store,
        anatomy: AnatomyStore,
        query: Query,
        deploys: DeploySource,
        stats: Callable[[], list[EndpointStats]],
        window_seconds: int = 600,
        now: Callable[[], float] = time.time,
        name_of: Callable[[str], str | None] | None = None,
    ) -> None:
        self._store = store
        self._anatomy = anatomy
        self._query = query
        self._deploys = deploys
        self._stats = stats
        self._window = window_seconds
        self._now = now
        #: IP de una base → nombre de la instancia (stack-lens), para no responder con "10.0.4.200".
        self._name_of = name_of

    def anatomy(self, service: str, endpoint: str) -> dict[str, Any] | None:
        latest = self._anatomy.latest(service, endpoint)
        if latest is None:
            return None
        yesterday = self._anatomy.near(service, endpoint, latest["at"] - DAY, YESTERDAY_TOLERANCE)
        return {
            **latest,
            "yesterday": yesterday,
            "compared": compare_anatomy(latest, yesterday),
            "history_24h": self._anatomy.history(service, endpoint, latest["at"] - DAY),
        }

    def sinks(self, hours: int = 2) -> dict[str, Any]:
        """Lo que se lleva más de la mitad de los pedidos lentos y no se ve (sin trazas, o una base), agrupado:
        a qué endpoints afecta y cuánto. Sale de la última anatomía de cada endpoint."""
        found: dict[str, dict[str, Any]] = {}
        for a in self._anatomy.latest_all(self._now() - hours * 3600):
            sink = a.get("sink")
            if not sink or sink["type"] == "servicio" or sink["traces"] < MIN_SINK_SHARE_OF_SAMPLE * a["traces"]:
                continue
            group = sink_group(sink["target"])
            row = found.setdefault(group, {"target": group, "type": sink["type"], "endpoints": []})
            row["endpoints"].append(
                {
                    "service": a["service"],
                    "endpoint": a["endpoint"],
                    "host": sink["target"],
                    "share_p50_pct": sink["share_p50_pct"],
                    "traces": sink["traces"],
                    "of": a["traces"],
                    "ms_p50": a["ms_p50"],
                }
            )
        rows = sorted(found.values(), key=lambda r: -len(r["endpoints"]))
        for r in rows:
            r["endpoints"].sort(key=lambda e: -e["share_p50_pct"])
        return {"window_hours": hours, "sinks": rows}

    def dependencies(self, service: str, hours: int = 1) -> dict[str, Any]:
        deps = service_dependencies(self._query, service, hours)
        if self._name_of is not None:
            for row in deps["calls"] + deps["called_by"]:
                host = row["name"].rsplit(":", 1)[0]
                if _IP.match(host):
                    row["instance"] = _part("instance", lambda h=host: self._name_of(h))  # type: ignore[misc]
        return deps

    def _endpoints(self, service: str) -> list[dict[str, Any]]:
        per_min = 60 / self._window
        mine = [s for s in self._stats() if s.service == service and s.span_kind == "server" and s.calls > 0]
        mine.sort(key=lambda s: -(s.calls * (s.p95_ms or 0)))
        out = []
        for s in mine[:TOP_ENDPOINTS]:
            a = self._anatomy.latest(service, s.endpoint)
            out.append(
                {
                    "endpoint": s.endpoint,
                    "per_min": round(s.calls * per_min, 1),
                    "error_pct": round(100 * s.errors / s.calls, 2) if s.calls else 0.0,
                    "p95_ms": round(s.p95_ms) if s.p95_ms is not None else None,
                    "p95_habitual_ms": round(s.base_p95_ms) if s.base_p95_ms is not None else None,
                    "anatomy": a["text"] if a else None,
                    "anatomy_at": a["at"] if a else None,
                }
            )
        return out

    def _changes(self, service: str) -> list[dict[str, Any]]:
        now = self._now()
        rows = []
        for d in sorted(self._deploys(service, now - DAY, now), key=lambda x: x.at):
            rows.append(
                {
                    "at": d.at,
                    "source": d.source,
                    "kind": d.kind or "unknown",
                    "what": change_words(d),
                    "changes_something": d.kind not in NOT_A_CHANGE and "build" not in d.source,
                    "reason": d.reason,
                    "detail": d.detail,
                    "commit": d.commit,
                    "author": d.author,
                }
            )
        return rows

    def brief(self, service: str, hours: int = 1) -> dict[str, Any]:
        insights = _part(
            "insights",
            lambda: [
                {
                    "kind": i["kind"],
                    "span_kind": i["span_kind"],
                    "endpoint": i["endpoint"],
                    "severity": i["severity"],
                    "importance": i.get("importance", "menor"),
                    "started_at": i["started_at"],
                    "summary": i["summary"],
                }
                for i in self._store.insights(state="active", service=service)
            ],
        )
        return {
            "service": service,
            "at": self._now(),
            "insights": insights,
            "endpoints": _part("endpoints", lambda: self._endpoints(service)),
            "dependencies": _part("dependencies", lambda: self.dependencies(service, hours)),
            "changes_24h": _part("changes", lambda: self._changes(service)),
        }
