"""Qué hallazgo importa: le pega a usuarios, ahora, a suficientes pedidos, y no es un pico de un momento.

`detect` marca todo lo que cambió contra lo habitual; con cientos de endpoints son decenas de hallazgos
y la lista deja de servir. Acá se separa lo **importante** (se muestra arriba) de lo **menor** (queda
contado por servicio). Un hallazgo es candidato si cumple la regla de su tipo, y es importante recién
cuando fue candidato `streak` corridas seguidas.

| Tipo | Candidato si… |
|---|---|
| Errores (endpoint propio) | fallan ≥ `min_failed` pedidos, o ≥ `min_error_ratio` con ≥ `real_traffic` pedidos |
| Caída de tráfico | cae ≥ `drop_ratio` (ya pide volumen ayer, ver `detect`) |
| Latencia (endpoint propio) | p95 ≥ `latency_factor` x lo habitual, ≥ `latency_min_ms` y es de los `top` con más tráfico |
| 4xx | 401/403 son ≥ `auth_ratio` de los pedidos, con ≥ `real_traffic` (que es nuevo ya lo pide `detect`) |
| Dependencia (span de cliente) | nunca: si arrastra a un endpoint propio, aparece en sus causas |

Sin I/O: se testea con números.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from trace_lens.detect import EndpointStats, Finding

Importance = Literal["importante", "menor"]
StatsKey = tuple[str, str, str]


@dataclass(frozen=True)
class Rules:
    min_failed: int = 20
    min_error_ratio: float = 0.05
    #: Pedidos en la ventana para decir que un endpoint tiene tráfico real.
    real_traffic: int = 100
    latency_factor: float = 2.0
    latency_min_ms: float = 1000.0
    #: Endpoints por servicio que cuentan como "de los que más se usan" para la latencia.
    top: int = 5
    drop_ratio: float = 0.9
    auth_codes: tuple[str, ...] = ("401", "403")
    auth_ratio: float = 0.5
    #: Corridas seguidas como candidato para ser importante (con una cada 2 min, 6 min).
    streak: int = 3


@dataclass(frozen=True)
class Assessment:
    candidate: bool
    #: Pedidos afectados en la ventana: fallidos, 4xx, los del endpoint lento o los que faltan.
    affected: float
    calls: float
    #: Por qué es candidato, en una frase corta ("12 % de error, 240 pedidos fallidos").
    reason: str


def stats_key(service: str, endpoint: str, span_kind: str) -> StatsKey:
    return (service, endpoint, span_kind)


def index_stats(stats: list[EndpointStats]) -> dict[StatsKey, EndpointStats]:
    return {stats_key(s.service, s.endpoint, s.span_kind): s for s in stats}


def busiest(stats: list[EndpointStats], top: int) -> set[StatsKey]:
    """Los `top` endpoints propios con más pedidos de cada servicio."""
    by_service: dict[str, list[EndpointStats]] = defaultdict(list)
    for s in stats:
        if s.span_kind == "server":
            by_service[s.service].append(s)
    out: set[StatsKey] = set()
    for items in by_service.values():
        for s in sorted(items, key=lambda x: -x.calls)[:top]:
            out.add(stats_key(s.service, s.endpoint, s.span_kind))
    return out


def _pct(x: float) -> str:
    return f"{x * 100:.0f} %" if x >= 0.1 else f"{x * 100:.1f} %"


def assess(f: Finding, s: EndpointStats | None, busy: set[StatsKey], rules: Rules) -> Assessment:
    calls = s.calls if s else 0.0
    if f.span_kind != "server":
        return Assessment(False, s.errors if s else 0.0, calls, "")
    if f.kind == "error_rate":
        failed = s.errors if s else 0.0
        ok = failed >= rules.min_failed or (f.value >= rules.min_error_ratio and calls >= rules.real_traffic)
        return Assessment(ok, failed, calls, f"{_pct(f.value)} de error, {failed:.0f} pedidos fallidos" if ok else "")
    if f.kind == "traffic_drop":
        missing = max(f.baseline - f.value, 0.0)
        drop = missing / f.baseline if f.baseline else 0.0
        ok = drop >= rules.drop_ratio
        return Assessment(ok, missing, calls, f"el tráfico cayó {_pct(drop)} contra ayer" if ok else "")
    if f.kind == "latency":
        key = stats_key(f.service, f.endpoint, f.span_kind)
        factor = f.value / f.baseline if f.baseline else 0.0
        ok = factor >= rules.latency_factor and f.value >= rules.latency_min_ms and key in busy
        return Assessment(ok, calls, calls, f"p95 {f.value / 1000:.1f} s, {factor:.1f} veces lo habitual" if ok else "")
    if f.kind == "http_4xx":
        auth = sum(n for code, n in f.codes if code in rules.auth_codes)
        ratio = auth / calls if calls else 0.0
        ok = calls >= rules.real_traffic and ratio >= rules.auth_ratio
        code = "/".join(c for c, n in f.codes if c in rules.auth_codes and n > 0)
        return Assessment(ok, s.http_4xx if s else 0.0, calls, f"{_pct(ratio)} de los pedidos dan {code}" if ok else "")
    return Assessment(False, 0.0, calls, "")


def next_streak(previous: int, candidate: bool) -> int:
    return previous + 1 if candidate else 0


def importance(streak: int, rules: Rules) -> Importance:
    return "importante" if streak >= rules.streak else "menor"
