"""Qué hay detrás de una dirección que aparece en las trazas (una IP o un host al que llama un servicio).

stack-lens dice qué instancia es (por IP, o por el registro de Route53 del nombre) y el Prometheus de
infraestructura dice cómo está: node_exporter por IP (``<ip>:9100``) y mongodb_exporter por el nombre
de la instancia (``<nombre>:``). Devuelve un estado corto ya calculado; la pantalla solo lo muestra.

Con ``at`` (el momento de una traza) las consultas se evalúan en ese instante y la IP se atribuye a la
instancia que la tenía entonces: una traza lenta de hace dos horas se ve con el estado de ese momento,
y además se informa el de ahora.
"""

from __future__ import annotations

import ipaddress
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from typing import Any

from trace_lens.callers import _ADDRESS

StackGet = Callable[[str], dict[str, Any]]
#: (PromQL, instante de evaluación o None para ahora) -> resultado.
PromQuery = Callable[[str, float | None], list[dict[str, Any]]]

CPU_WARN, CPU_CRIT = 85.0, 95.0
MEM_WARN, MEM_CRIT = 90.0, 97.0
DISK_WARN, DISK_CRIT = 85.0, 95.0
#: Conexiones usadas sobre las disponibles en Mongo.
CONN_WARN = 80.0
#: Operaciones esperando el lock global.
QUEUE_WARN = 10.0
#: Un Mongo con menos de esta antigüedad se reinició hace poco.
RECENT_RESTART_S = 3600
#: Sistemas de archivos que no son discos de la máquina.
_FS_SKIP = "tmpfs|overlay|squashfs|nfs|nfs4|vfat|ramfs|devtmpfs|fuse.*"

_RANK = {"ok": 0, "unknown": 0, "warn": 1, "crit": 2}


def _is_ip(address: str) -> bool:
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return True


def _ts(raw: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(raw)).timestamp() if raw else None
    except ValueError:
        return None


def _holder_at(body: dict[str, Any], address: str, at: float) -> dict[str, Any] | None:
    """La instancia que tenía la IP en ``at`` según el historial de stack-lens, si lo hay."""
    for h in body.get("recent_holders") or []:
        first, last = _ts(h.get("first_seen")), _ts(h.get("last_seen"))
        if first is not None and last is not None and first <= at <= last and h.get("name"):
            return {
                "id": h.get("resource_id"),
                "name": h.get("name"),
                "ip": address,
                "type": (h.get("attrs") or {}).get("instance_type"),
                "state": None,
            }
    return None


def instances_for(address: str, stack_get: StackGet, at: float | None = None) -> list[dict[str, Any]]:
    """Instancias EC2 detrás de ``address``: por IP (la que la tenía en ``at``, si se pide un momento),
    o por el registro de Route53 del nombre."""
    if _is_ip(address):
        body = stack_get(f"/ip/{address}")
        holder = _holder_at(body, address, at) if at is not None else None
        if holder is not None:
            return [holder]
        return [
            {
                "id": i.get("id"),
                "name": i.get("name"),
                "ip": i.get("private_ip") or address,
                "type": i.get("instance_type"),
                "state": i.get("state"),
            }
            for i in body.get("instances") or []
        ]
    body = stack_get(f"/domain/{urllib.parse.quote(address, safe='')}")
    found = [
        {
            "id": ip.get("instance_id"),
            "name": ip.get("instance"),
            "ip": ip.get("ip"),
            "type": None,
            "state": ip.get("state"),
        }
        for record in body.get("route53") or []
        for ip in ((record.get("target") or {}).get("ips") or [])
        if ip.get("instance")
    ]
    if found:
        return found
    # Sin registro con instancia: lo que resolvió el DNS, si es una IP nuestra.
    for ip in (body.get("dns") or [])[:3]:
        if _is_ip(ip):
            found += instances_for(ip, stack_get)
    return found


def _value(query: PromQuery, expr: str, at: float | None) -> float | None:
    rows = query(expr, at)
    return round(float(rows[0]["value"][1]), 1) if rows else None


def host_status(query: PromQuery, ip: str, at: float | None = None) -> dict[str, Any] | None:
    """CPU, memoria y el disco más lleno de node_exporter; None si la máquina no tiene exporter."""
    inst = f'instance="{ip}:9100"'
    up = _value(query, f"up{{{inst}}}", at)
    if up is None:
        return None
    disks = query(
        f'100 * (1 - node_filesystem_avail_bytes{{{inst},fstype!~"{_FS_SKIP}"}}'
        f' / node_filesystem_size_bytes{{{inst},fstype!~"{_FS_SKIP}"}})',
        at,
    )
    fullest = max(disks, key=lambda r: float(r["value"][1]), default=None)
    return {
        "up": up == 1,
        "cpu_pct": _value(query, f'100 * (1 - avg(rate(node_cpu_seconds_total{{{inst},mode="idle"}}[5m])))', at),
        "mem_pct": _value(
            query, f"100 * (1 - node_memory_MemAvailable_bytes{{{inst}}} / node_memory_MemTotal_bytes{{{inst}}})", at
        ),
        "disk_pct": round(float(fullest["value"][1]), 1) if fullest else None,
        "disk_mount": (fullest or {}).get("metric", {}).get("mountpoint"),
    }


def mongo_status(query: PromQuery, name: str, at: float | None = None) -> dict[str, Any] | None:
    """Conexiones, operaciones, cola y uptime de mongodb_exporter; None si esa instancia no tiene."""
    inst = f'instance="{name}:"'
    up = _value(query, f"mongodb_up{{{inst}}}", at)
    if up is None:
        return None
    conns = {r["metric"].get("conn_type"): float(r["value"][1]) for r in query(f"mongodb_ss_connections{{{inst}}}", at)}
    current, available = conns.get("current"), conns.get("available")
    used = round(100 * current / (current + available), 1) if current is not None and available else None
    return {
        "up": up == 1,
        "connections": int(current) if current is not None else None,
        "connections_used_pct": used,
        "ops_per_s": _value(query, f"sum(rate(mongodb_ss_opcounters{{{inst}}}[5m]))", at),
        "queue": _value(query, f'sum(mongodb_ss_globalLock_currentQueue{{{inst},count_type="total"}})', at),
        "uptime_s": _value(query, f"mongodb_ss_uptime{{{inst}}}", at),
    }


def _level(value: float | None, warn: float, crit: float) -> str:
    if value is None:
        return "unknown"
    return "crit" if value >= crit else "warn" if value >= warn else "ok"


def checks(host: dict[str, Any] | None, mongo: dict[str, Any] | None) -> list[dict[str, str]]:
    """Un chequeo por dato, con su estado y una frase corta."""
    out: list[dict[str, str]] = []
    if mongo is not None:
        if not mongo["up"]:
            out.append({"what": "mongodb", "state": "crit", "text": "MongoDB no responde al exporter"})
        else:
            uptime = mongo.get("uptime_s")
            if uptime is not None and uptime < RECENT_RESTART_S:
                out.append(
                    {"what": "uptime", "state": "warn", "text": f"MongoDB se reinició hace {round(uptime / 60)} min"}
                )
            used = mongo.get("connections_used_pct")
            if used is not None:
                state = "warn" if used >= CONN_WARN else "ok"
                out.append({"what": "connections", "state": state, "text": f"{mongo['connections']} conexiones"})
            queue = mongo.get("queue")
            if queue is not None and queue >= QUEUE_WARN:
                out.append({"what": "queue", "state": "warn", "text": f"{int(queue)} operaciones esperando el lock"})
    if host is not None:
        if not host["up"]:
            out.append({"what": "host", "state": "crit", "text": "node_exporter no responde"})
        else:
            for what, label, value, warn, crit in (
                ("cpu", "CPU", host.get("cpu_pct"), CPU_WARN, CPU_CRIT),
                ("memory", "Memoria", host.get("mem_pct"), MEM_WARN, MEM_CRIT),
                ("disk", f"Disco {host.get('disk_mount') or ''}".strip(), host.get("disk_pct"), DISK_WARN, DISK_CRIT),
            ):
                if value is not None:
                    out.append({"what": what, "state": _level(value, warn, crit), "text": f"{label} {value:.0f} %"})
    return out


def _worst(found_checks: list[dict[str, str]]) -> str:
    return max((c["state"] for c in found_checks), key=lambda s: _RANK[s], default="unknown")


def _snapshot(query: PromQuery, inst: dict[str, Any], at: float | None) -> dict[str, Any]:
    mongo = mongo_status(query, inst["name"], at) if inst.get("name") else None
    host = host_status(query, inst["ip"], at) if inst.get("ip") else None
    found_checks = checks(host, mongo)
    return {"host": host, "mongo": mongo, "checks": found_checks, "status": _worst(found_checks)}


def describe_entity(address: str, stack_get: StackGet, query: PromQuery, at: float | None = None) -> dict[str, Any]:
    """Qué es ``address`` (instancia, tipo) y cómo estaba en ``at`` (o ahora), según sus exporters.
    Con ``at``, ``now`` trae el estado actual para compararlo."""
    if not _ADDRESS.fullmatch(address):
        raise ValueError("dirección inválida: solo IP o nombre de host")
    found = instances_for(address, stack_get, at)
    if not found:
        return {
            "address": address,
            "known": False,
            "kind": "external",
            "status": "unknown",
            "checks": [],
            "at": at,
        }
    inst = found[0]
    snap = _snapshot(query, inst, at)
    host, mongo, found_checks, status = snap["host"], snap["mongo"], snap["checks"], snap["status"]
    out = {
        "address": address,
        "known": True,
        "kind": "mongodb" if mongo is not None else "host",
        "name": inst.get("name"),
        "instance_id": inst.get("id"),
        "instance_type": inst.get("type"),
        "ip": inst.get("ip"),
        "state": inst.get("state"),
        "monitored": {"host": host is not None, "mongo": mongo is not None},
        "status": status,
        "checks": found_checks,
        "host": host,
        "mongo": mongo,
        "at": at,
    }
    if at is not None:
        current = _snapshot(query, inst, None)
        out["now"] = {"status": current["status"], "checks": current["checks"]}
    return out


class TtlCache:
    """Respuestas por clave durante ``ttl`` segundos: el mapa pide las mismas entidades seguido."""

    def __init__(self, ttl: float = 60, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._items: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str, load: Callable[[], Any]) -> Any:
        now = self._clock()
        with self._lock:
            hit = self._items.get(key)
            if hit and now - hit[0] < self._ttl:
                return hit[1]
        value = load()
        with self._lock:
            self._items[key] = (now, value)
        return value

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._items[key] = (self._clock(), value)
