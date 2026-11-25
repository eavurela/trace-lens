"""Dónde se va el tiempo de un endpoint, a partir de una muestra de sus trazas lentas.

Por traza: cuánto del pedido se lleva cada cosa que el servicio llama (otro servicio con trazas, una base
o algo externo que no manda trazas), cuánto es código propio, cuál es la llamada sin hijos que se lleva
más de la mitad (el "cuello" que la cascada no explica) y dónde nació el error si lo hubo. La muestra se
resume en medianas. Nada de I/O: entra la traza parseada y sale un dict.
"""

from __future__ import annotations

import base64
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

#: Desde qué parte del pedido una sola llamada sin hijos es "el cuello".
SINK_SHARE = 0.5
TOP_DEPS = 6
KIND = {
    "SPAN_KIND_SERVER": "server",
    "SPAN_KIND_CLIENT": "client",
    "SPAN_KIND_INTERNAL": "internal",
    "SPAN_KIND_PRODUCER": "producer",
    "SPAN_KIND_CONSUMER": "consumer",
}


@dataclass(frozen=True)
class Span:
    span_id: str
    parent_id: str | None
    service: str
    name: str
    kind: str
    start_ms: float
    end_ms: float
    attrs: dict[str, str]
    error: bool = False
    message: str = ""

    @property
    def ms(self) -> float:
        return self.end_ms - self.start_ms


def _hex(b64: str | None) -> str | None:
    return base64.b64decode(b64).hex() if b64 else None


def _value(v: dict[str, Any]) -> str:
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in v:
            return str(v[key])
    return ""


def parse_spans(body: dict[str, Any]) -> list[Span]:
    """Spans de una traza de Tempo (OTLP JSON) con tiempos y atributos."""
    trace = body.get("trace", body) if isinstance(body, dict) else {}
    out: list[Span] = []
    for rs in trace.get("resourceSpans") or []:
        res = {a.get("key"): _value(a.get("value") or {}) for a in (rs.get("resource") or {}).get("attributes") or []}
        service = res.get("service.name") or "desconocido"
        for ss in rs.get("scopeSpans") or []:
            for s in ss.get("spans") or []:
                status = s.get("status") or {}
                out.append(
                    Span(
                        span_id=_hex(s.get("spanId")) or "",
                        parent_id=_hex(s.get("parentSpanId")),
                        service=service,
                        name=s.get("name") or "",
                        kind=KIND.get(s.get("kind") or "", "internal"),
                        start_ms=int(s.get("startTimeUnixNano") or 0) / 1e6,
                        end_ms=int(s.get("endTimeUnixNano") or 0) / 1e6,
                        attrs={a.get("key"): _value(a.get("value") or {}) for a in s.get("attributes") or []},
                        error=status.get("code") == "STATUS_CODE_ERROR",
                        message=status.get("message") or "",
                    )
                )
    return out


def _host(attrs: dict[str, str]) -> str:
    url = attrs.get("url.full") or attrs.get("http.url") or ""
    if url.startswith("http"):
        return urlsplit(url).netloc
    host = attrs.get("server.address") or attrs.get("net.peer.name") or attrs.get("network.peer.address") or ""
    port = attrs.get("server.port") or attrs.get("net.peer.port") or ""
    return f"{host}:{port}" if host and port and port not in ("80", "443") else host


def target_of(span: Span, children: dict[str, list[Span]]) -> tuple[str, str]:
    """(a quién llamó, tipo): un servicio con trazas, una base o algo externo sin trazas."""
    server = next((c for c in children.get(span.span_id, []) if c.kind == "server"), None)
    if server is not None:
        return server.service, "servicio"
    system = span.attrs.get("db.system.name") or span.attrs.get("db.system")
    if system:
        db = span.attrs.get("db.namespace") or span.attrs.get("db.name") or ""
        coll = span.attrs.get("db.collection.name") or span.attrs.get("db.mongodb.collection") or ""
        where = ".".join(p for p in (db, coll) if p) or _host(span.attrs) or system
        return f"{system} {where}", "base"
    return _host(span.attrs) or span.name, "externo"


def _union_ms(intervals: list[tuple[float, float]]) -> float:
    total, end = 0.0, float("-inf")
    for a, b in sorted(intervals):
        if b <= end:
            continue
        total += b - max(a, end)
        end = b
    return total


def _descendants(root: Span, children: dict[str, list[Span]]) -> list[Span]:
    out, stack, seen = [], [root], {root.span_id}
    while stack:
        span = stack.pop()
        out.append(span)
        for c in children.get(span.span_id, []):
            if c.span_id not in seen:
                seen.add(c.span_id)
                stack.append(c)
    return out


def _error_origin(spans: list[Span], children: dict[str, list[Span]]) -> str | None:
    def error_below(s: Span) -> bool:
        return any(c.error or error_below(c) for c in children.get(s.span_id, []))

    for s in sorted(spans, key=lambda x: x.start_ms):
        if s.error and not error_below(s):
            return f"{s.service} · {s.name}" + (f": {s.message[:160]}" if s.message else "")
    return None


def trace_anatomy(spans: list[Span], service: str, endpoint: str) -> dict[str, Any] | None:
    """Una traza: el span del endpoint y en qué se le fue el tiempo. None si el endpoint no está."""
    roots = [s for s in spans if s.kind == "server" and s.service == service and s.name == endpoint]
    if not roots:
        return None
    # El endpoint puede aparecer varias veces en la traza: el más lento es el que la trajo a la muestra.
    root = max(roots, key=lambda s: s.ms)
    total = root.ms
    if total <= 0:
        return None
    children: dict[str, list[Span]] = defaultdict(list)
    for s in spans:
        if s.parent_id and s.parent_id != s.span_id:
            children[s.parent_id].append(s)
    below = _descendants(root, children)

    def clip(s: Span) -> tuple[float, float]:
        return max(s.start_ms, root.start_ms), min(s.end_ms, root.end_ms)

    exits = [s for s in below if s.kind == "client" and s.service == service]
    grouped: dict[tuple[str, str], list[Span]] = defaultdict(list)
    for s in exits:
        grouped[target_of(s, children)].append(s)
    deps = [
        {"target": t, "type": kind, "ms": round(_union_ms([clip(s) for s in calls])), "calls": len(calls)}
        for (t, kind), calls in grouped.items()
    ]
    deps.sort(key=lambda d: -d["ms"])

    leaves = [s for s in below if s.kind == "client" and not children.get(s.span_id)]
    big = max(leaves, key=lambda s: s.ms, default=None)
    sink = None
    if big is not None and big.ms / total >= SINK_SHARE:
        t, kind = target_of(big, children)
        sink = {"target": t, "type": kind, "ms": round(big.ms), "share": round(big.ms / total, 2)}
    return {
        "ms": round(total),
        "self_ms": round(total - _union_ms([clip(s) for s in exits])),
        "deps": deps,
        "sink": sink,
        "error_origin": _error_origin(below, children),
    }


def _fmt_ms(ms: float) -> str:
    return f"{round(ms)} ms" if ms < 1000 else f"{ms / 1000:.2f} s".replace(".", ",")


def _sentence(s: dict[str, Any]) -> str:
    text = f"En {s['traces']} trazas de más de {_fmt_ms(s['threshold_ms'])} (p50 {_fmt_ms(s['ms_p50'])})"
    top = s["deps"][0] if s["deps"] else None
    if top and top["share_p50_pct"] >= 30:
        how = {
            "externo": "la traza no sigue del otro lado: no manda trazas o no propaga el contexto",
            "base": "base",
            "servicio": "servicio con trazas",
        }[top["type"]]
        text += f": el {top['share_p50_pct']} % del tiempo es {top['target']} ({how})"
    else:
        text += ": el tiempo está repartido"
    if s["self_share_p50_pct"] >= 30:
        text += f"; el código propio del servicio se lleva el {s['self_share_p50_pct']} %"
    sink = s.get("sink")
    if sink and (not top or sink["target"] != top["target"]):
        text += f"; más abajo, el cuello es {sink['target']} ({sink['share_p50_pct']} % del pedido)"
    text += "."
    if s["errors"]:
        e = s["errors"][0]
        text += f" {e['traces']} de {s['traces']} con error, nace en {e['origin']}."
    return text


def summarize(
    service: str, endpoint: str, traces: list[dict[str, Any]], threshold_ms: float, at: float
) -> dict[str, Any]:
    """La muestra en medianas: peso de cada dependencia, código propio, cuello y errores."""
    n = len(traces)
    shares: dict[tuple[str, str], list[float]] = defaultdict(list)
    ms: dict[tuple[str, str], list[float]] = defaultdict(list)
    calls: dict[tuple[str, str], list[int]] = defaultdict(list)
    for t in traces:
        for d in t["deps"]:
            key = (d["target"], d["type"])
            shares[key].append(d["ms"] / t["ms"])
            ms[key].append(d["ms"])
            calls[key].append(d["calls"])
    deps = []
    for key, values in shares.items():
        padded = values + [0.0] * (n - len(values))  # en las trazas donde no aparece pesa 0
        deps.append(
            {
                "target": key[0],
                "type": key[1],
                "share_p50_pct": round(100 * statistics.median(padded)),
                "ms_p50": round(statistics.median(ms[key])),
                "calls_per_trace": round(statistics.fmean(calls[key]), 1),
                "in_traces": len(values),
            }
        )
    deps.sort(key=lambda d: (-d["share_p50_pct"], -d["ms_p50"]))
    sinks = Counter((t["sink"]["target"], t["sink"]["type"]) for t in traces if t.get("sink"))
    sink = None
    if sinks:
        (target, kind), count = sinks.most_common(1)[0]
        share = [t["sink"]["share"] for t in traces if t.get("sink") and t["sink"]["target"] == target]
        sink = {"target": target, "type": kind, "traces": count, "share_p50_pct": round(100 * statistics.median(share))}
    errors = Counter(t["error_origin"] for t in traces if t.get("error_origin"))
    out = {
        "service": service,
        "endpoint": endpoint,
        "at": at,
        "traces": n,
        "threshold_ms": round(threshold_ms),
        "ms_p50": round(statistics.median([t["ms"] for t in traces])) if traces else 0,
        "self_share_p50_pct": round(100 * statistics.median([t["self_ms"] / t["ms"] for t in traces])) if traces else 0,
        "deps": deps[:TOP_DEPS],
        "sink": sink,
        "errors": [{"origin": o, "traces": c} for o, c in errors.most_common(3)],
        "trace_ids": [t["trace_id"] for t in traces if t.get("trace_id")][:5],
    }
    out["text"] = _sentence(out) if traces else "Sin trazas en la muestra."
    return out
