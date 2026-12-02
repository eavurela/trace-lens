"""Logs de un servicio alrededor de un momento de una traza, desde lazy-loki.

La traza muchas veces no trae el error real (un `catch` que responde 502 y solo lo escribe en el log). Esto trae
de Loki, en una ventana de segundos, solo las líneas de error, aviso o que nombran la traza: sin colores, con
mails y tokens tapados, las repetidas una vez con su cantidad y con tope. Una consulta chica, no logs crudos.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from trace_lens.chain import KNOWN_ERRORS, scrub

NS = 1_000_000_000
#: Líneas que trae Loki como máximo (antes de agrupar y recortar).
FETCH_LIMIT = 200
LINE_CHARS = 400
JOB_RE = re.compile(r"^[\w.@-]{1,120}$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LEVELS = "error|warn|exception|fatal|unhandled|reject|traceback|panic"
#: Query strings largas (filtros, ids): se acortan para que el mensaje de error del final no quede afuera.
_LONG_QUERY = re.compile(r"\?[^\s]{40,}")
#: Líneas de acceso que anduvieron (`200 GET /api/x?... message OK`): pasan el filtro si la query dice "error",
#: pero son ruido.
_ACCESS_OK = re.compile(r"(?<!\d)[23]\d\d (GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) ")

QueryRange = Callable[[str, int, int, int], list[tuple[int, str]]]


def clip(text: str, limit: int = LINE_CHARS) -> str:
    """Recorta el medio, no el final: el error suele estar al final de la línea."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    return text[:head] + " … " + text[-(limit - head - 3) :]


def logql(job: str, env: str, trace_id: str | None = None) -> str:
    pattern = _LEVELS + (f"|{trace_id}" if trace_id else "")
    return f'{{job="{job}", env="{env}"}} |~ "(?i)({pattern})"'


class TraceLogs:
    def __init__(self, query_range: QueryRange, job_of: Callable[[str], str | None]) -> None:
        self._query = query_range
        self._job_of = job_of

    def around(
        self,
        service: str,
        at: float,
        *,
        before: float = 5,
        after: float = 10,
        trace_id: str | None = None,
        env: str = "prod",
        limit: int = 40,
    ) -> dict[str, Any]:
        job = self._job_of(service) or service
        if not JOB_RE.fullmatch(job):
            job = service
        rows = self._query(logql(job, env, trace_id), int((at - before) * NS), int((at + after) * NS), FETCH_LIMIT)
        grouped: dict[str, dict[str, Any]] = {}
        for ts, raw in sorted(rows):
            if _ACCESS_OK.search(raw) and not (trace_id and trace_id in raw):
                continue
            text = clip(scrub(_LONG_QUERY.sub("?…", " ".join(_ANSI.sub("", raw).split())), 10_000))
            if text in grouped:
                grouped[text]["count"] += 1
                continue
            grouped[text] = {
                "at": round(ts / NS - at, 3),
                "text": text,
                "count": 1,
                "trace": bool(trace_id and trace_id in raw),
            }
            hint = next((h for pattern, h in KNOWN_ERRORS if pattern.search(raw)), None)
            if hint:
                grouped[text]["hint"] = hint
        lines = list(grouped.values())
        return {
            "service": service,
            "job": job,
            "env": env,
            "window": {"from": -before, "to": after},
            "lines": lines[:limit],
            "total": len(rows),
            "truncated": len(lines) > limit or len(rows) >= FETCH_LIMIT,
        }


def loki_query_range(get_json: Callable[..., Any], base_url: str, tenant: str) -> QueryRange:
    """`query_range` de Loki en modo log (forward): lista de (ts_ns, línea)."""

    def query(q: str, start_ns: int, end_ns: int, limit: int) -> list[tuple[int, str]]:
        body = get_json(
            f"{base_url}/loki/api/v1/query_range",
            {"query": q, "start": start_ns, "end": end_ns, "limit": limit, "direction": "forward"},
            headers={"X-Scope-OrgID": tenant} if tenant else None,
            timeout=30,
        )
        return [
            (int(ts), line)
            for stream in (body.get("data") or {}).get("result") or []
            for ts, line in stream.get("values") or []
        ]

    return query
