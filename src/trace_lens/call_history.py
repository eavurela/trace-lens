"""La misma llamada en otras trazas recientes: cuántas fallaron y cuántas anduvieron.

Una traza sola no dice si una llamada falla siempre o fue una vez. Dos búsquedas chicas en Tempo (con error y
sin error, en la última media hora y una muestra acotada) separan "falla siempre: credencial, configuración o
ruta" de "a veces: el dato o el momento". Es una muestra, no un conteo total: alcanza para ver el patrón.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

NS = 1_000_000_000
WINDOW_SECONDS = 1800
AFTER_SECONDS = 120
SAMPLE_TRACES = 60

SearchBody = Callable[[str, float, float, int], dict[str, Any]]


def _q(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def history_query(call: dict[str, Any], *, error: bool) -> str:
    host, method = _q(call.get("host") or call["callee"]), _q(call.get("method") or "")
    where = [
        f'resource.service.name="{_q(call["caller"])}"',
        "kind=client",
        "status=error" if error else "status!=error",
        f'(span.server.address="{host}" || span.net.peer.name="{host}" || span.url.full=~"https?://{host}[:/].*")',
    ]
    if method:
        where.append(f'(span.http.request.method="{method}" || span.http.method="{method}")')
    return "{" + " && ".join(where) + "}"


def _count(body: dict[str, Any]) -> tuple[int, list[float]]:
    spans = 0
    starts: list[float] = []
    for t in body.get("traces") or []:
        sets = t.get("spanSets") or ([t["spanSet"]] if t.get("spanSet") else [])
        n = sum(int(s.get("matched") or len(s.get("spans") or [])) for s in sets)
        if n:
            spans += n
            starts.append(int(t.get("startTimeUnixNano") or 0) / NS)
    return spans, starts


def call_history(search: SearchBody, call: dict[str, Any], at: float) -> dict[str, Any] | None:
    """Fallidas y buenas de esa llamada en la última media hora (muestra); None si Tempo no respondió."""
    start, end = at - WINDOW_SECONDS, at + AFTER_SECONDS
    try:
        failed, fail_starts = _count(search(history_query(call, error=True), start, end, SAMPLE_TRACES))
        ok, _ = _count(search(history_query(call, error=False), start, end, SAMPLE_TRACES))
    except Exception as exc:  # noqa: BLE001 - sin historial la cadena sigue
        log.warning("historial de %s -> %s: %s", call.get("caller"), call.get("callee"), type(exc).__name__)
        return None
    first = min(fail_starts) if fail_starts else None
    return {
        "window_min": WINDOW_SECONDS // 60,
        "failed": failed,
        "ok": ok,
        "first_failure_min": round((at - first) / 60) if first is not None else None,
        "sample": f"hasta {SAMPLE_TRACES} trazas de cada lado",
    }


def history_signal(h: dict[str, Any] | None, call: dict[str, Any]) -> dict[str, str] | None:
    if not h or h["failed"] + h["ok"] == 0:
        return None
    what = f"{call['caller']} → {call['callee']} {call.get('method') or ''}".rstrip()
    window = f"en los últimos {h['window_min']} min"
    if h["ok"] == 0 and h["failed"] >= 2:
        since = f" (la primera de la muestra, hace {h['first_failure_min']} min)" if h["first_failure_min"] else ""
        return {
            "kind": "historial",
            "text": f"{what} {window}: falló las {h['failed']} veces que se vio y ninguna anduvo{since}. Falla "
            "siempre: credencial, configuración, ruta o destino caído, no el dato de este pedido.",
        }
    if h["ok"] > 0 and h["failed"] > 0:
        return {
            "kind": "historial",
            "text": f"{what} {window}: falló {h['failed']} y anduvo {h['ok']} (muestra). La misma llamada a "
            "veces anda: depende del dato o del momento.",
        }
    return None
