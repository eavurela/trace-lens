"""Cada ``anatomy_seconds``: la anatomía de los endpoints que importan, con una muestra chica de trazas lentas.

Los endpoints salen de las métricas que el detector ya leyó (tráfico × p95) más los que tienen un hallazgo
abierto. Por endpoint, una búsqueda en Tempo de las trazas más lentas que su p95 habitual y unas pocas
trazas leídas enteras. La carga es acotada: ``endpoints × (1 + sample)`` pedidos por corrida.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

from trace_lens.anatomy import parse_spans, summarize, trace_anatomy
from trace_lens.anatomy_store import AnatomyStore
from trace_lens.detect import EndpointStats

log = logging.getLogger("trace_lens.anatomy")

#: Llamadas mínimas en la ventana del detector para que valga la pena mirar un endpoint.
MIN_CALLS = 30
#: Ventanas en las que se buscan trazas lentas: la reciente y, si no alcanza, la última hora.
WINDOWS = (900, 3600)
MIN_SAMPLE = 3


class TraceSource(Protocol):
    def search(self, query: str, start: float, end: float, limit: int) -> list[str]: ...
    def trace(self, trace_id: str) -> dict[str, Any]: ...


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def slow_query(service: str, endpoint: str, threshold_ms: float) -> str:
    return (
        f'{{resource.service.name="{_label(service)}" && name="{_label(endpoint)}" '
        f"&& kind=server && duration > {int(threshold_ms)}ms}}"
    )


def pick_endpoints(stats: list[EndpointStats], active: set[tuple[str, str]], top: int) -> list[EndpointStats]:
    """Los ``top`` endpoints de servidor con más tráfico × p95, más los que tienen un hallazgo abierto."""
    servers = [s for s in stats if s.span_kind == "server" and s.p95_ms is not None]
    busy = sorted((s for s in servers if s.calls >= MIN_CALLS), key=lambda s: -(s.calls * (s.p95_ms or 0)))[:top]
    keys = {(s.service, s.endpoint) for s in busy}
    flagged = [s for s in servers if (s.service, s.endpoint) in active and (s.service, s.endpoint) not in keys]
    return busy + flagged


class AnatomyJob:
    def __init__(
        self,
        store: AnatomyStore,
        tempo: TraceSource,
        sample: int = 8,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._tempo = tempo
        self._sample = sample
        self._now = now

    def endpoint(self, st: EndpointStats) -> dict[str, Any] | None:
        """La anatomía de un endpoint: trazas más lentas que su p95 habitual (o el actual si no hay base)."""
        threshold = st.base_p95_ms or st.p95_ms or 0.0
        now = self._now()
        query = slow_query(st.service, st.endpoint, threshold)
        ids: list[str] = []
        for window in WINDOWS:
            ids = self._tempo.search(query, now - window, now, self._sample)
            if len(ids) >= MIN_SAMPLE:
                break
        traces = []
        for trace_id in ids[: self._sample]:
            try:
                a = trace_anatomy(parse_spans(self._tempo.trace(trace_id)), st.service, st.endpoint)
            except Exception:  # noqa: BLE001 - una traza que no se puede leer no frena la muestra
                log.warning("no se pudo leer la traza %s", trace_id, exc_info=True)
                continue
            if a is not None:
                traces.append({**a, "trace_id": trace_id})
        if not traces:
            return None
        summary = summarize(st.service, st.endpoint, traces, threshold, now)
        summary["p95_ms"] = round(st.p95_ms) if st.p95_ms else None
        summary["p95_habitual_ms"] = round(st.base_p95_ms) if st.base_p95_ms else None
        self._store.save(summary)
        return summary

    def run(self, stats: list[EndpointStats], active: set[tuple[str, str]], top: int) -> dict[str, int]:
        done = failed = 0
        for st in pick_endpoints(stats, active, top):
            try:
                done += self.endpoint(st) is not None
            except Exception:  # noqa: BLE001 - Tempo lento en un endpoint no corta la corrida
                failed += 1
                log.warning("falló la anatomía de %s %s", st.service, st.endpoint, exc_info=True)
        return {"endpoints": done, "failed": failed}
