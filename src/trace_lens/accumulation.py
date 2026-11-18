"""Servicios que acumulan memoria o CPU: el piso de cada tarea sube y no baja hasta que la tarea se reinicia.

Los datos son las métricas por contenedor del collector de OTel (receiver docker_stats, etiquetas de ECS).
Prometheus calcula el piso de cada hora de cada tarea (``min_over_time``): lo que queda después de que el GC
libera, o la CPU de base sin picos. Acá se juzga la forma de ese piso:

- **acumula**: creció bastante, el último tercio sigue subiendo de forma pareja (la mayoría de las horas sube y
  ningún salto solo explica la subida) y casi nunca bajó (una fuga no baja);
- **se_estabiliza**: creció y se aplanó (arranque, cachés que llegan a su tope);
- **estable**: no creció, o sube y baja con el tráfico;
- **pocos_datos**: la tarea vive hace menos de ``MIN_HOURS`` en la ventana (con menos de un día, la subida del
  pico diario o un escalón se confunden con una fuga).

Cada tarea (task ARN) es una vida: al reiniciar, ECS crea otra tarea, así que no hace falta cortar la serie.
Un servicio acumula si acumula al menos la mitad de sus tareas con datos.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Protocol

HOUR = 3600
MIB = 2**20
MIN_HOURS = 24
#: Cuánto puede bajar el piso (sobre su rango) para seguir contando como "no baja".
MAX_DRAWDOWN = 0.25
#: Subida pareja del último tercio: horas que suben y cuánto de la subida puede venir de un solo salto.
MIN_UP_SHARE = 0.6
MAX_JUMP_SHARE = 0.5

#: Memoria en MiB: crecimiento mínimo y pendiente mínima del último tercio.
MEM_MIN_GROWTH = 20.0
MEM_MIN_RATIO = 0.15
MEM_MIN_SLOPE = 1.0
MEM_SLOPE_RATIO = 0.005
#: CPU en milicores (1000 = un core entero).
CPU_MIN_GROWTH = 10.0
CPU_MIN_RATIO = 0.25
CPU_MIN_SLOPE = 2.0
CPU_SLOPE_RATIO = 0.02

KEYS = ("ecs_task_family", "ecs_container_name", "ecs_task_arn")
BY = "max by (ecs_task_family, ecs_container_name, ecs_task_arn)"


class Prom(Protocol):
    def query(self, query: str) -> list[dict[str, Any]]: ...

    def query_range(self, query: str, start: float, end: float, step: int) -> list[dict[str, Any]]: ...


def _slope(values: list[float]) -> float:
    """Pendiente por mínimos cuadrados, en unidades por punto (por hora)."""
    n = len(values)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2
    mean_y = sum(values) / n
    num = sum((i - mean_x) * (v - mean_y) for i, v in enumerate(values))
    den = sum((i - mean_x) ** 2 for i in range(n))
    return num / den


def _drawdown(values: list[float]) -> float:
    """La mayor bajada desde un máximo anterior."""
    top, worst = values[0], 0.0
    for v in values:
        top = max(top, v)
        worst = max(worst, top - v)
    return worst


def _steady_rise(values: list[float]) -> bool:
    """Sube parejo: la mayoría de los pasos suben y ningún salto solo hace la subida (un escalón no es fuga)."""
    steps = [b - a for a, b in zip(values, values[1:], strict=False)]
    rise = sum(d for d in steps if d > 0)
    if not steps or rise <= 0:
        return False
    ups = sum(d > 0 for d in steps) / len(steps)
    return ups >= MIN_UP_SHARE and max(steps) <= MAX_JUMP_SHARE * rise


def floor_trend(
    floors: list[float], min_slope: float, min_growth: float, min_growth_ratio: float
) -> dict[str, Any]:
    """Veredicto sobre los pisos horarios de una tarea (ya sin la primera hora, que es el arranque)."""
    if len(floors) < MIN_HOURS:
        return {"verdict": "pocos_datos", "hours": len(floors)}
    first, last = floors[0], floors[-1]
    growth = last - first
    tail = floors[-max(3, len(floors) // 3) :]
    slope_last = _slope(tail)
    span = max(floors) - min(floors)
    keeps_up = span == 0 or _drawdown(floors) <= MAX_DRAWDOWN * span
    grew = growth >= min_growth and growth >= min_growth_ratio * max(first, 0.0)
    if grew and keeps_up and slope_last >= min_slope and _steady_rise(tail):
        verdict = "acumula"
    elif grew and keeps_up:
        verdict = "se_estabiliza"
    else:
        verdict = "estable"
    return {
        "verdict": verdict,
        "hours": len(floors),
        "first": round(first, 1),
        "last": round(last, 1),
        "growth": round(growth, 1),
        "slope_last": round(slope_last, 2),
    }


def _key(metric: dict[str, str]) -> tuple[str, str, str]:
    return tuple(metric.get(k, "") for k in KEYS)  # type: ignore[return-value]


def _floors(rows: list[dict[str, Any]], scale: float) -> dict[tuple[str, str, str], list[float]]:
    """Pisos horarios por tarea, sin el primer punto (hora de arranque, o una hora cortada por la ventana)."""
    out = {}
    for r in rows:
        values = [float(v) / scale for _, v in r.get("values", [])]
        if r["metric"].get("ecs_task_family"):
            out[_key(r["metric"])] = values[1:]
    return out


def _instant(rows: list[dict[str, Any]], scale: float = 1.0) -> dict[tuple[str, str, str], float]:
    return {_key(r["metric"]): float(r["value"][1]) / scale for r in rows}


def _service_verdict(trends: list[dict[str, Any]]) -> str:
    judged = [t for t in trends if t["verdict"] != "pocos_datos"]
    if not judged:
        return "pocos_datos" if trends else "sin_datos"
    leaking = sum(t["verdict"] == "acumula" for t in judged)
    if leaking >= max(1, math.ceil(len(judged) / 2)):
        return "acumula"
    if any(t["verdict"] == "se_estabiliza" for t in judged):
        return "se_estabiliza"
    return "estable"


def _memory(tasks: list[tuple[str, dict[str, Any]]], limit: dict, current: dict) -> dict[str, Any]:
    trends = [t for _, t in tasks]
    leaking = [(k, t) for k, t in tasks if t["verdict"] == "acumula"]
    to_limit = [
        (limit[k] - current.get(k, t["last"])) / t["slope_last"]
        for k, t in leaking
        if k in limit and t["slope_last"] > 0
    ]
    judged = [t for t in trends if t["verdict"] != "pocos_datos"]
    return {
        "verdict": _service_verdict(trends),
        "tasks": len(judged),
        "accumulating": len(leaking),
        "mib_per_hour": max((t["slope_last"] for _, t in leaking), default=None),
        "growth_mib": max((t["growth"] for t in judged), default=None),
        "last_mib": round(max((current[k] for k, _ in tasks if k in current), default=0.0)) or None,
        "limit_mib": round(max((limit[k] for k, _ in tasks if k in limit), default=0.0)) or None,
        "hours_to_limit": round(max(0.0, min(to_limit)), 1) if to_limit else None,
    }


def _cpu(tasks: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    trends = [t for _, t in tasks]
    judged = [t for t in trends if t["verdict"] != "pocos_datos"]
    leaking = [t for t in judged if t["verdict"] == "acumula"]
    return {
        "verdict": _service_verdict(trends),
        "tasks": len(judged),
        "accumulating": len(leaking),
        "millicores_per_hour": max((t["slope_last"] for t in leaking), default=None),
        "growth_millicores": max((t["growth"] for t in judged), default=None),
        "last_floor_millicores": max((t["last"] for t in judged), default=None),
    }


def _overall(mem: str, cpu: str) -> str:
    for verdict in ("acumula", "se_estabiliza", "estable", "pocos_datos"):
        if verdict in (mem, cpu):
            return verdict
    return "sin_datos"


def _judge(floors: dict, min_slope: float, min_growth: float, ratio: float, slope_ratio: float) -> dict:
    return {
        k: floor_trend(v, max(min_slope, slope_ratio * (v[0] if v else 0)), min_growth, ratio)
        for k, v in floors.items()
    }


def cluster_accumulation(prom: Prom, cluster: str, hours: int, now: float) -> dict[str, Any]:
    """Qué servicios del cluster acumulan memoria o CPU en las últimas ``hours`` horas."""
    sel = f'{{ecs_cluster_name="{cluster}",ecs_task_family!=""}}'
    start, end = now - hours * HOUR, now
    mem_rows = prom.query_range(f"min_over_time(container_memory_usage_total_bytes{sel}[1h])", start, end, HOUR)
    cpu_rows = prom.query_range(
        f"min_over_time(rate(container_cpu_usage_nanoseconds_total{sel}[5m])[1h:5m]) / 1e9", start, end, HOUR
    )
    limit = _instant(prom.query(f"{BY}(container_memory_usage_limit_bytes{sel})"), MIB)
    current = _instant(prom.query(f"{BY}(container_memory_usage_total_bytes{sel})"), MIB)
    restarts = _instant(prom.query(f"{BY}(max_over_time(container_restarts_total{sel}[{hours}h]))"))

    mem = _judge(_floors(mem_rows, MIB), MEM_MIN_SLOPE, MEM_MIN_GROWTH, MEM_MIN_RATIO, MEM_SLOPE_RATIO)
    cpu = _judge(_floors(cpu_rows, 1 / 1000), CPU_MIN_SLOPE, CPU_MIN_GROWTH, CPU_MIN_RATIO, CPU_SLOPE_RATIO)

    by_service: dict[tuple[str, str], dict[str, list]] = defaultdict(lambda: {"mem": [], "cpu": []})
    for k, t in mem.items():
        by_service[k[:2]]["mem"].append((k, t))
    for k, t in cpu.items():
        by_service[k[:2]]["cpu"].append((k, t))

    services = []
    for (family, container), tasks in by_service.items():
        m, c = _memory(tasks["mem"], limit, current), _cpu(tasks["cpu"])
        services.append(
            {
                "service": family,
                "container": container,
                "verdict": _overall(m["verdict"], c["verdict"]),
                "memory": m,
                "cpu": c,
                "restarts": int(sum(v for k, v in restarts.items() if k[:2] == (family, container))),
            }
        )
    order = {"acumula": 0, "se_estabiliza": 1, "estable": 2, "pocos_datos": 3, "sin_datos": 4}
    services.sort(
        key=lambda s: (
            order[s["verdict"]],
            s["memory"]["hours_to_limit"] if s["memory"]["hours_to_limit"] is not None else math.inf,
            -(s["memory"]["mib_per_hour"] or 0),
            -(s["cpu"]["millicores_per_hour"] or 0),
        )
    )
    summary: dict[str, int] = defaultdict(int)
    for s in services:
        summary[s["verdict"]] += 1
    return {
        "cluster": cluster,
        "hours": hours,
        "summary": {**summary, "services": len(services)},
        "rules": {
            "piso": "mínimo de cada hora de cada tarea (lo que queda después del GC); se descarta la primera hora",
            "acumula": f"memoria: creció ≥ {MEM_MIN_GROWTH:g} MiB y ≥ {MEM_MIN_RATIO:.0%}, el último tercio "
            f"sube ≥ {MEM_MIN_SLOPE:g} MiB/h de forma pareja (≥ {MIN_UP_SHARE:.0%} de las horas sube y ningún salto "
            f"pasa del {MAX_JUMP_SHARE:.0%} de la subida) y el piso no bajó más de {MAX_DRAWDOWN:.0%} de su rango; "
            f"CPU: igual con ≥ {CPU_MIN_GROWTH:g} milicores, ≥ {CPU_MIN_RATIO:.0%} y ≥ {CPU_MIN_SLOPE:g} milicores/h",
            "servicio": "acumula si acumula al menos la mitad de sus tareas con datos",
            "min_horas": MIN_HOURS,
        },
        "services": services,
    }
