"""Firma de una falla: lo que la identifica sin los datos del pedido.

Servicio y endpoint donde nace, la llamada que falla (quién, a qué destino, método, ruta con los ids como
comodín, código) y el error normalizado (sin números, ids ni valores entre comillas). Dos trazas de la misma
falla dan la misma firma aunque cambien el usuario, el id o el monto: el panel la usa para no investigar dos
veces lo mismo (y para darle a la IA la conclusión anterior cuando hubo un deploy en el medio).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from trace_lens.examine import templatize

_QUOTED = re.compile(r"(\"[^\"]*\"|'[^']*')")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_NUM = re.compile(r"\d+")
_SPACES = re.compile(r"\s+")


def normalize(text: str) -> str:
    """El mensaje sin lo que cambia de un pedido a otro: valores entre comillas, ids, números."""
    t = (text or "").lower()
    t = _QUOTED.sub(lambda m: m.group(0)[0] + "…" + m.group(0)[0], t)
    t = _HEX.sub("#", t)
    t = _NUM.sub("#", t)
    return _SPACES.sub(" ", t).strip()[:160]


def _route(target: str) -> str:
    path = (target or "").split("?", 1)[0]
    return templatize(path)[0] if path else ""


def signature_of(chain: dict[str, Any]) -> dict[str, Any] | None:
    if not chain.get("found"):
        return None
    steps = chain.get("steps") or []
    origin = next((s for s in steps if s.get("span_id") == chain.get("origin_span")), steps[-1] if steps else {})
    failing = [
        c
        for c in (chain.get("calls") or []) + (chain.get("origin_calls") or [])
        if c.get("error") or (c.get("status_code") or 0) >= 400
    ]
    call = failing[-1] if failing else None
    errors = [origin.get("message") or ""] + [
        f"{e.get('type', '')}: {e.get('message', '')}" for e in origin.get("exceptions") or []
    ]
    parts = {
        "origin": f"{origin.get('service', '?')} {origin.get('route') or origin.get('name', '')}".strip(),
        "status": origin.get("status_code"),
        "call": (
            f"{call['caller']} → {call['callee']} {call.get('method', '')} {_route(call.get('target', ''))} "
            f"{call.get('status_code') or ''}".strip()
            if call
            else ""
        ),
        "error": normalize(" | ".join(e for e in errors if e.strip(" :"))),
    }
    raw = "\n".join(f"{k}={v}" for k, v in parts.items())
    text = " · ".join(str(v) for v in (parts["origin"], parts["status"], parts["call"], parts["error"]) if v)
    return {"key": hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16], "text": text, "parts": parts}
