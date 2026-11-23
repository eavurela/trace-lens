"""Cuánto le cuesta cada pedido a una dependencia: por endpoint raíz, cuántas llamadas le hace por
traza, con qué tamaño de página y qué parte del tiempo del pedido se va en esas llamadas.

Responde "cada página de listado hace 6 búsquedas, 2 de 250 documentos" sin abrir trazas enteras:
una sola búsqueda de Tempo con la URL de los spans de cliente. Es una muestra (``limit`` trazas);
los términos que busca la gente no salen de acá, solo la colección y ``per_page``.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from typing import Any
from urllib.parse import parse_qs, urlsplit

from trace_lens.callers import PEER_ATTRIBUTES, Searcher, _span_sets, callers_query

TOP_ROOTS = 8
MAX_ADDRESSES = 10


def fanout_query(addresses: list[str]) -> str:
    """Spans de cliente hacia cualquiera de ``addresses``, con su URL."""
    if not addresses or len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"entre 1 y {MAX_ADDRESSES} direcciones")
    for address in addresses:
        callers_query(address)  # valida cada dirección
    match = " || ".join(f'span.{attr}="{a}"' for a in addresses for attr in PEER_ATTRIBUTES)
    return f"{{kind=client && ({match})}} | select(span.url.full, span.http.url)"


def _url(span: dict[str, Any]) -> str:
    for attr in span.get("attributes") or []:
        if attr.get("key") in ("url.full", "http.url"):
            value = (attr.get("value") or {}).get("stringValue") or ""
            if value.startswith("http"):
                return value
    return ""


def call_shape(url: str) -> tuple[str, str]:
    """(colección o ruta, per_page) de una llamada; sin la búsqueda ni los filtros."""
    if not url:
        return ("?", "-")
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    target = segments[1] if len(segments) > 1 and segments[0] == "collections" else parts.path or "/"
    per_page = (parse_qs(parts.query).get("per_page") or ["-"])[0]
    return (target, per_page)


def _ms(span: dict[str, Any]) -> float:
    return int(span.get("durationNanos") or 0) / 1e6


def _new_root() -> dict[str, Any]:
    return {"calls": [], "dep_ms": [], "trace_ms": [], "shapes": Counter()}


def _row(service: str, name: str, r: dict[str, Any]) -> dict[str, Any]:
    shares = [d / t for d, t in zip(r["dep_ms"], r["trace_ms"], strict=True) if t > 0]
    shown = sum(r["shapes"].values()) or 1
    return {
        "root_service": service,
        "root": name,
        "traces": len(r["calls"]),
        "calls_per_trace": round(statistics.fmean(r["calls"]), 1),
        "calls_per_trace_max": max(r["calls"]),
        "calls": [
            {"target": t, "per_page": p, "share_pct": round(100 * n / shown)}
            for (t, p), n in r["shapes"].most_common(4)
        ],
        "dependency_ms_p50": round(statistics.median(r["dep_ms"])),
        "trace_ms_p50": round(statistics.median(r["trace_ms"])),
        "dependency_share_p50_pct": round(100 * statistics.median(shares)) if shares else None,
    }


def summarize_fanout(body: dict[str, Any], limit: int) -> dict[str, Any]:
    """Por endpoint raíz: trazas, llamadas por traza, forma de las llamadas y peso en el tiempo."""
    traces = body.get("traces") or []
    roots: dict[tuple[str, str], dict[str, Any]] = defaultdict(_new_root)
    for trace in traces:
        key = (trace.get("rootServiceName") or "?", trace.get("rootTraceName") or "?")
        calls, shown_ms, shown = 0, 0.0, 0
        for span_set in _span_sets(trace):
            spans = span_set.get("spans") or []
            calls += int(span_set.get("matched") or len(spans))
            shown += len(spans)
            shown_ms += sum(_ms(s) for s in spans)
            roots[key]["shapes"].update(call_shape(_url(s)) for s in spans)
        if not calls:
            continue
        # Tempo muestra hasta 5 spans por set: el resto se estima con el promedio de los mostrados.
        roots[key]["calls"].append(calls)
        roots[key]["dep_ms"].append(shown_ms * calls / shown if shown else 0.0)
        roots[key]["trace_ms"].append(float(trace.get("durationMs") or 0))
    rows = [_row(s, n, r) for (s, n), r in roots.items() if r["calls"]]
    rows.sort(key=lambda r: (-r["traces"] * r["calls_per_trace"], r["root"]))
    return {"sampled_traces": len(traces), "truncated": len(traces) >= limit, "by_root": rows[:TOP_ROOTS]}


def find_fanout(tempo: Searcher, addresses: list[str], start: float, end: float, limit: int) -> dict[str, Any]:
    body = tempo.search_body(fanout_query(addresses), start, end, limit)
    return {"addresses": addresses, **summarize_fanout(body, limit)}
