"""De quién depende un servicio y quién lo llama, desde el grafo de servicios que Tempo ya calcula.

El generador de métricas de Tempo publica en Prometheus cada relación cliente → servidor
(``traces_service_graph_*``): pedidos, fallidos y latencia de los dos lados. Las bases aparecen con
``connection_type="database"`` y lo que no manda trazas como nodo virtual. Sin leer una sola traza.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

PREFIX = "traces_service_graph_request"
#: Por debajo de esto (pedidos por segundo) una relación es ruido.
MIN_RATE = 0.001
TYPE = {"database": "base", "virtual_node": "sin trazas", "messaging_system": "mensajería", "": "servicio"}

Query = Callable[[str], list[dict[str, Any]]]


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def graph_queries(service: str, hours: int) -> dict[str, str]:
    """Las relaciones del servicio como cliente (``out``) y como servidor (``in``), ahora y ayer."""
    w, s = f"{hours}h", _esc(service)
    out: dict[str, str] = {}
    for side, me, other, seconds in (("out", "client", "server", "client"), ("in", "server", "client", "server")):
        sel = f'{me}="{s}"'
        for suffix, offset in (("", ""), ("_yesterday", " offset 1d")):
            out[f"{side}_rate{suffix}"] = (
                f"sum by ({other}, connection_type) (rate({PREFIX}_total{{{sel}}}[{w}]{offset}))"
            )
            out[f"{side}_p95{suffix}"] = (
                f"histogram_quantile(0.95, sum by ({other}, le) "
                f"(rate({PREFIX}_{seconds}_seconds_bucket{{{sel}}}[{w}]{offset})))"
            )
        out[f"{side}_failed"] = f"sum by ({other}) (rate({PREFIX}_failed_total{{{sel}}}[{w}]))"
        out[f"{side}_failed_yesterday"] = (
            f"sum by ({other}) (rate({PREFIX}_failed_total{{{sel}}}[{w}] offset 1d))"
        )
    return out


def _num(raw: Any) -> float | None:
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return None
    return n if n == n and n not in (float("inf"), float("-inf")) else None


def _by(results: dict[str, list[dict[str, Any]]], name: str, label: str) -> dict[str, float]:
    out = {}
    for s in results.get(name) or []:
        v = _num((s.get("value") or [0, None])[1])
        if v is not None:
            out[s["metric"].get(label, "")] = v
    return out


def _rows(results: dict[str, list[dict[str, Any]]], side: str, label: str) -> list[dict[str, Any]]:
    types = {
        s["metric"].get(label, ""): s["metric"].get("connection_type", "") for s in results.get(f"{side}_rate") or []
    }
    rate = _by(results, f"{side}_rate", label)
    rate_y = _by(results, f"{side}_rate_yesterday", label)
    p95 = _by(results, f"{side}_p95", label)
    p95_y = _by(results, f"{side}_p95_yesterday", label)
    failed = _by(results, f"{side}_failed", label)
    failed_y = _by(results, f"{side}_failed_yesterday", label)
    rows = []
    for name, r in rate.items():
        if r < MIN_RATE:
            continue
        kind = TYPE.get(types.get(name, ""), types.get(name, ""))
        if name == "user":
            kind = "usuarios (entrada)"
        rows.append(
            {
                "name": name,
                "type": kind,
                "per_min": round(r * 60, 1),
                "per_min_yesterday": round(rate_y[name] * 60, 1) if name in rate_y else None,
                "error_pct": round(100 * failed.get(name, 0.0) / r, 2),
                "error_pct_yesterday": (
                    round(100 * failed_y.get(name, 0.0) / rate_y[name], 2) if rate_y.get(name) else None
                ),
                "p95_ms": round(p95[name] * 1000) if name in p95 else None,
                "p95_ms_yesterday": round(p95_y[name] * 1000) if name in p95_y else None,
            }
        )
    rows.sort(key=lambda x: -x["per_min"])
    return rows


def service_dependencies(query: Query, service: str, hours: int = 1) -> dict[str, Any]:
    """Lo que el servicio llama (``calls``) y quién lo llama (``called_by``), con tráfico, error y p95
    de la última ``hours`` contra la misma ventana de ayer."""
    results = {name: query(q) for name, q in graph_queries(service, hours).items()}
    return {
        "service": service,
        "window_hours": hours,
        "calls": _rows(results, "out", "server"),
        "called_by": _rows(results, "in", "client"),
    }
