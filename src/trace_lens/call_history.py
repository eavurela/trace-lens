"""La misma llamada en otras trazas recientes: cuántas fallaron y cuántas anduvieron.

Una traza sola no dice si una llamada falla siempre o fue una vez. Dos búsquedas chicas en Tempo (con error y
sin error, en la última media hora y una muestra acotada) separan "falla siempre: credencial, configuración o
ruta" de "a veces: el dato o el momento". Es una muestra, no un conteo total: alcanza para ver el patrón.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from trace_lens.examine import templatize

log = logging.getLogger(__name__)

NS = 1_000_000_000
WINDOW_SECONDS = 1800
AFTER_SECONDS = 120
SAMPLE_TRACES = 60

SearchBody = Callable[[str, float, float, int], dict[str, Any]]
_DATA_SEGMENT = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$|@|•")


def _q(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def path_regex(target: str) -> str:
    """Ruta de la llamada como regex: sin query y con los ids como comodín (`/api/x/123` → `/api/x/[^/]+`)."""
    path = (target or "").split("?", 1)[0]
    if not path or path == "/":
        return ""
    # IPs, mails y segmentos enmascarados también son datos del pedido, no parte de la ruta (ipapi: /api/<ip>).
    segs = ["{id}" if _DATA_SEGMENT.search(seg) else seg for seg in templatize(path)[0].split("/")]
    return re.escape("/".join(segs)).replace(re.escape("{id}"), "[^/?]+")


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
    path = path_regex(call.get("target") or "")
    if not method and not path and call.get("name"):
        # Sin HTTP (una base, una cola): la misma operación, no todo lo que va a ese host.
        where.append(f'name="{_q(call["name"])}"')
    if path:
        # La misma ruta, venga en url.full, url.path o http.target/http.url (según la versión de la instrumentación).
        p = _q(path)
        where.append(
            f'(span.url.full=~"https?://[^/]+{p}([?#].*)?" || span.url.path=~"{p}" || '
            f'span.http.target=~"{p}([?#].*)?" || span.http.url=~"https?://[^/]+{p}([?#].*)?")'
        )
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


def _always_means(code: Any) -> str:
    """Qué quiere decir "falla siempre" según el código: no es lo mismo un 401 que un 422 o un 500."""
    code = code if isinstance(code, int) else 0
    if code in (401, 403):
        return "Falla siempre por credencial o permiso (la que manda el llamador o la que exige esa ruta), no el dato."
    if code in (400, 409, 422):
        return (
            "Es una validación o regla del destino que rechaza siempre lo que se manda por esta ruta: o el "
            "llamador arma mal el pedido, o intenta algo que la regla no permite (y debería evitarlo antes). "
            "No es el destino caído."
        )
    if code in (404, 405):
        return "Esa ruta o ese método no existe en el destino: el llamador usa una ruta o un verbo equivocado."
    return "Falla siempre: configuración, ruta o destino caído, no el dato de este pedido."


def history_signal(h: dict[str, Any] | None, call: dict[str, Any]) -> dict[str, str] | None:
    if not h or h["failed"] + h["ok"] == 0:
        return None
    route = (call.get("target") or "").split("?", 1)[0] or ("" if call.get("method") else call.get("name") or "")
    what = f"{call['caller']} → {call['callee']} {call.get('method') or ''} {route}".rstrip()
    window = f"en los últimos {h['window_min']} min"
    if h["ok"] == 0 and h["failed"] >= 2:
        since = f" (la primera de la muestra, hace {h['first_failure_min']} min)" if h["first_failure_min"] else ""
        return {
            "kind": "historial",
            "text": f"{what} {window}: falló las {h['failed']} veces que se vio y ninguna anduvo{since}. "
            + _always_means(call.get("status_code")),
        }
    if h["ok"] > 0 and h["failed"] > 0:
        return {
            "kind": "historial",
            "text": f"{what} {window}: falló {h['failed']} y anduvo {h['ok']} (muestra). La misma llamada a "
            "veces anda: depende del dato o del momento.",
        }
    return None
