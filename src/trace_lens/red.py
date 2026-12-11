"""RED (tráfico, errores, latencia) ya calculado, para la API pública (trace-api).

- ``services_red`` y ``endpoints_red``: la última corrida del detector (ventana actual, base de 24 h y
  tráfico de ayer a esta hora). No consultan nada: leen lo que el detector ya trajo de Prometheus.
- ``compare_hours``: las últimas horas completas contra las mismas de ayer, desde la base horaria guardada.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any, Literal

from trace_lens.baseline import HOUR, Baseline, quantile
from trace_lens.detect import EndpointStats

Sort = Literal["traffic", "errors", "slow"]
KIND = {"server": "SPAN_KIND_SERVER", "client": "SPAN_KIND_CLIENT"}


def _pct(part: float, total: float) -> float:
    return round(100 * part / total, 2) if total else 0.0


def _ms(v: float | None) -> int | None:
    return round(v) if v is not None else None


def _ratio(now: float | None, before: float | None) -> float | None:
    return round(now / before, 2) if now is not None and before else None


def services_red(stats: list[EndpointStats], window_s: int) -> list[dict[str, Any]]:
    """Un renglón por servicio con tráfico (spans de servidor), ordenados por tráfico."""
    per_min = 60 / window_s
    by: dict[str, list[EndpointStats]] = {}
    for s in stats:
        if s.span_kind == "server" and s.calls > 0:
            by.setdefault(s.service, []).append(s)
    out = []
    for service, eps in by.items():
        calls = sum(e.calls for e in eps)
        slowest = max(eps, key=lambda e: e.p95_ms or 0)
        yday = [e.calls_yesterday for e in eps if e.calls_yesterday is not None]
        out.append(
            {
                "service": service,
                "per_min": round(calls * per_min, 1),
                "per_min_yesterday": round(sum(yday) * per_min, 1) if yday else None,
                "error_pct": _pct(sum(e.errors for e in eps), calls),
                "error_pct_habitual": _pct(sum(e.base_errors for e in eps), sum(e.base_calls for e in eps)),
                "endpoints": len(eps),
                "slowest": {
                    "endpoint": slowest.endpoint,
                    "p95_ms": _ms(slowest.p95_ms),
                    "p95_habitual_ms": _ms(slowest.base_p95_ms),
                },
            }
        )
    return sorted(out, key=lambda r: -r["per_min"])


def _endpoint_row(e: EndpointStats, per_min: float) -> dict[str, Any]:
    return {
        "endpoint": e.endpoint,
        "per_min": round(e.calls * per_min, 1),
        "per_min_yesterday": round(e.calls_yesterday * per_min, 1) if e.calls_yesterday is not None else None,
        "error_pct": _pct(e.errors, e.calls),
        "error_pct_habitual": _pct(e.base_errors, e.base_calls),
        "http_4xx_pct": _pct(e.http_4xx, e.calls),
        "p95_ms": _ms(e.p95_ms),
        "p95_habitual_ms": _ms(e.base_p95_ms),
        "p95_vs_habitual": _ratio(e.p95_ms, e.base_p95_ms),
    }


def endpoints_red(
    stats: list[EndpointStats], service: str, kind: str, sort: Sort, limit: int, window_s: int
) -> list[dict[str, Any]]:
    """Endpoints (``server``) o dependencias (``client``) de un servicio, por tráfico, errores o lentitud."""
    per_min = 60 / window_s
    mine = [s for s in stats if s.service == service and s.span_kind == kind and s.calls > 0]
    keys = {
        "traffic": lambda e: -e.calls,
        "errors": lambda e: (-e.errors, -e.calls),
        "slow": lambda e: (-(e.p95_ms or 0), -e.calls),
    }
    return [_endpoint_row(e, per_min) for e in sorted(mine, key=keys[sort])[:limit]]


def _sum_rows(rows: list[Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        acc = out.setdefault(r["span_name"], {"calls": 0.0, "errors": 0.0, "buckets": {}})
        acc["calls"] += r["calls"]
        acc["errors"] += r["errors"]
        for le, n in json.loads(r["buckets"]).items():
            acc["buckets"][le] = acc["buckets"].get(le, 0.0) + n
    return out


def _p95_ms(buckets: dict[str, float]) -> int | None:
    q = quantile(0.95, buckets)
    return round(q * 1000) if q is not None else None


def compare_hours(
    base: Baseline, service: str, hours: int, now: float, window_s: int, kind: str = "server", limit: int = 20
) -> dict[str, Any]:
    """Las últimas ``hours`` horas completas contra las mismas horas de ayer, por endpoint."""
    top = base.top_hour(now, window_s)
    today_ends = [top - i * HOUR for i in range(hours)]
    yday_ends = [e - 24 * HOUR for e in today_ends]
    today_rows = base.rows(service, KIND[kind], today_ends)
    yday_rows = base.rows(service, KIND[kind], yday_ends)
    today, yday = _sum_rows(today_rows), _sum_rows(yday_rows)
    out = []
    for name, t in today.items():
        y = yday.get(name, {"calls": 0.0, "errors": 0.0, "buckets": {}})
        out.append(
            {
                "endpoint": name,
                "calls": round(t["calls"]),
                "calls_yesterday": round(y["calls"]),
                "traffic_change_pct": round(100 * (t["calls"] - y["calls"]) / y["calls"], 1) if y["calls"] else None,
                "error_pct": _pct(t["errors"], t["calls"]),
                "error_pct_yesterday": _pct(y["errors"], y["calls"]),
                "p95_ms": _p95_ms(t["buckets"]),
                "p95_ms_yesterday": _p95_ms(y["buckets"]),
            }
        )
    out.sort(key=lambda r: -r["calls"])
    return {
        "service": service,
        "kind": kind,
        "hours": hours,
        "until": top,
        "hours_available": {
            "today": len(base.done_among(today_ends)),
            "yesterday": len(base.done_among(yday_ends)),
        },
        "endpoints": out[:limit],
    }


class RedService:
    """Lo que usan las rutas ``/red`` y ``/compare``: la última corrida del detector y la base horaria."""

    def __init__(
        self,
        stats: Callable[[], list[EndpointStats]],
        base: Baseline,
        window_s: int,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._stats = stats
        self._base = base
        self._window = window_s
        self._now = now

    def ready(self) -> bool:
        return bool(self._stats())

    def services(self) -> dict[str, Any]:
        return {"window_s": self._window, "services": services_red(self._stats(), self._window)}

    def endpoints(self, service: str, kind: str, sort: Sort, limit: int) -> dict[str, Any]:
        rows = endpoints_red(self._stats(), service, kind, sort, limit, self._window)
        return {"service": service, "kind": kind, "sort": sort, "window_s": self._window, "endpoints": rows}

    def compare(self, service: str, hours: int, kind: str, limit: int) -> dict[str, Any]:
        return compare_hours(self._base, service, hours, self._now(), self._window, kind, limit)
