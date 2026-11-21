"""Quién llama a un host según las trazas: los servicios con spans de cliente hacia esa dirección.

Sirve para lo que la configuración no dice: un servicio que toma el destino de una base o de la
cuenta del tenant (nodeapi y Typesense) no lo tiene en sus variables, pero sus spans sí lo nombran.
Busca la dirección en los atributos nuevos y viejos de OpenTelemetry; resume en el servicio.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Protocol

#: Donde un span de cliente nombra a quién llama (convención nueva y vieja).
PEER_ATTRIBUTES = ("network.peer.address", "server.address", "net.peer.name", "net.peer.ip")
_ADDRESS = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


class Searcher(Protocol):
    def search_body(self, query: str, start: float, end: float, limit: int) -> dict[str, Any]:
        """La respuesta de búsqueda de Tempo con los atributos de ``select``."""


def callers_query(address: str) -> str:
    """TraceQL de los spans de cliente hacia ``address`` (IP o nombre), con el servicio que llama."""
    if not _ADDRESS.fullmatch(address):
        raise ValueError("dirección inválida: solo IP o nombre de host")
    match = " || ".join(f'span.{attr}="{address}"' for attr in PEER_ATTRIBUTES)
    return f"{{kind=client && ({match})}} | select(resource.service.name)"


def _span_sets(trace: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in (trace.get("spanSets") or [trace.get("spanSet")]) if s]


def _service(span: dict[str, Any]) -> str | None:
    for attr in span.get("attributes") or []:
        if attr.get("key") == "service.name":
            return (attr.get("value") or {}).get("stringValue")
    return None


def summarize_callers(body: dict[str, Any], limit: int) -> dict[str, Any]:
    """Por servicio que llama: en cuántas trazas de la muestra aparece y cuántas llamadas suma."""
    traces = body.get("traces") or []
    seen: dict[str, int] = defaultdict(int)
    calls: dict[str, int] = defaultdict(int)
    for trace in traces:
        in_trace: set[str] = set()
        for span_set in _span_sets(trace):
            services = {s for s in map(_service, span_set.get("spans") or []) if s}
            # "matched" cuenta todas las llamadas del set, no solo las que Tempo devolvió.
            for service in services:
                calls[service] += int(span_set.get("matched") or len(span_set.get("spans") or []))
            in_trace |= services
        for service in in_trace:
            seen[service] += 1
    callers = [{"service": s, "traces": seen[s], "calls": calls[s]} for s in seen]
    callers.sort(key=lambda c: (-c["traces"], -c["calls"], c["service"]))
    return {"sampled_traces": len(traces), "truncated": len(traces) >= limit, "callers": callers}


def find_callers(tempo: Searcher, address: str, start: float, end: float, limit: int) -> dict[str, Any]:
    body = tempo.search_body(callers_query(address), start, end, limit)
    return {"address": address, **summarize_callers(body, limit)}
