"""¿Es una falla esperable? Veredicto previo, calculado con la cadena, antes de que la lea la IA.

Los modelos tienden a convertir lo normal en un bug y proponer cambios de código. Acá se reconocen tres casos
con los datos que ya trae la cadena:

- sesion_usuario: 401/403 de una ruta de sesión o login que a veces anda (call_history): la credencial es la de
  quien usa el sistema (token o sesión vencidos). Si falla siempre no entra: eso es credencial del servicio.
- negocio: el servicio llamado respondió 4xx a propósito con una regla propia (un código como
  DESTINATION_DEBT_ALREADY_PAID o una frase), no una validación de forma del pedido ("must be number").
- artefacto: falta un recurso en AWS (imagen de ECR, objeto de S3, cola): hay que construirlo o publicarlo.

Devuelve una señal `esperable` (o `pedido_mal_armado` si el 4xx es de forma) con el porqué. No decide solo:
la guía le dice al modelo que la verifique y que proponga cambios únicamente si el código maneja mal el caso.
"""

from __future__ import annotations

import re
from typing import Any

Chain = dict[str, Any]

_SESSION_PATH = re.compile(
    r"session|token|login|logout|signin|auth|userinfo|refresh|oauth|openid|sso|/me(\b|/|$)", re.IGNORECASE
)
#: Validación de forma del pedido: el que llama lo arma mal (bug del que llama, no regla de negocio).
_SHAPE = re.compile(
    r"must be|must have|must match|is required|required propert|should be|should have|invalid type|"
    r"not allowed|additionalpropert|is not a valid|validationerror|unexpected token|cannot be null|"
    r"expected .* (got|received)|cast to|not a number|nan\b",
    re.IGNORECASE,
)
_BUSINESS_CODE = re.compile(r"\b[A-Z][A-Z0-9]*(_[A-Z0-9]+){2,}\b")
_MISSING = re.compile(
    r"ImageNotFound|RepositoryNotFound|NoSuchKey|NoSuchBucket|QueueDoesNotExist|ParameterNotFound|"
    r"ResourceNotFoundException|LogGroupNotFound",
)
_BUSINESS_CODES = (400, 409, 412, 422)


def _calls(c: Chain) -> list[dict[str, Any]]:
    return (c.get("calls") or []) + (c.get("origin_calls") or [])


def _texts(step: dict[str, Any]) -> list[str]:
    return [
        t for t in [step.get("message") or ""] + [e.get("message") or "" for e in step.get("exceptions") or []] if t
    ]


def _history_call(c: Chain) -> dict[str, Any] | None:
    h = c.get("call_history") or {}
    for call in _calls(c):
        if (call.get("caller"), call.get("callee")) == (h.get("caller"), h.get("callee")) and (
            call.get("status_code") or 0
        ) >= 400:
            return call
    return None


def _user_session(c: Chain) -> dict[str, str] | None:
    h = c.get("call_history") or {}
    call = _history_call(c)
    if not call or call.get("status_code") not in (401, 403):
        return None
    if not (int(h.get("ok") or 0) > 0 and int(h.get("failed") or 0) > 0):
        return None
    if not _SESSION_PATH.search(str(call.get("target") or call.get("name") or "")):
        return None
    entry = ((c.get("steps") or [{}])[0]).get("status_code")
    tail = (
        f" Ojo: el pedido de entrada respondió {entry}; si un 401 de sesión termina en un 5xx, el bug es ese manejo."
        if isinstance(entry, int) and entry >= 500
        else ""
    )
    return {
        "kind": "esperable",
        "rule": "sesion_usuario",
        "text": f"Probablemente esperable: {call['caller']} → {call['callee']} {call.get('method') or ''} "
        f"{str(call.get('target') or '').split('?')[0]} respondió {call['status_code']} y la misma llamada anduvo "
        f"{h['ok']} veces y falló {h['failed']} en {h.get('window_min', 30)} min. Es una ruta de sesión: la "
        "credencial es la de quien usa el sistema (token o sesión vencidos o cerrados), no la del servicio. "
        "No es un bug salvo que el código lo maneje mal (no pide volver a entrar, lo convierte en 5xx)." + tail,
    }


def _business(c: Chain) -> dict[str, str] | None:
    """El 4xx que respondió un servicio a propósito, con su motivo, en el servicio que lo decidió."""
    rejected = {
        x["callee"]: x["status_code"]
        for x in _calls(c)
        if x.get("reached") and x.get("status_code") in _BUSINESS_CODES and x.get("callee")
    }
    for st in reversed(c.get("steps") or []):
        if st.get("service") not in rejected or (st.get("status_code") or 0) >= 500:
            continue
        for text in _texts(st):
            code = rejected[st["service"]]
            short = text if len(text) <= 160 else text[:157] + "…"
            if _SHAPE.search(text):
                return {
                    "kind": "pedido_mal_armado",
                    "rule": "forma",
                    "text": f"{st['service']} rechazó con {code} por la forma del pedido («{short}»): no es una regla "
                    "de negocio, el que llama lo arma mal. Eso sí es un bug del que llama.",
                }
            if code == 400 and not _BUSINESS_CODE.search(text):
                continue
            return {
                "kind": "esperable",
                "rule": "negocio",
                "text": f"Probablemente esperable: {st['service']} respondió {code} a propósito con una regla propia "
                f"(«{short}»), sin excepción ni 5xx. Es la respuesta del negocio a este pedido (el dato del usuario "
                "no cumple la regla), no una falla del sistema. Es un bug solo si la regla está mal, si el que llama "
                "debía evitarla antes o si alguien de arriba la convierte en 5xx." + _apart(c, st["service"], code),
            }
    return None


def _apart(c: Chain, service: str, code: int) -> str:
    """Otras fallas de la misma traza que no son esa regla: el veredicto no las cubre."""
    others: list[str] = []
    for x in _calls(c):
        status = x.get("status_code") or 0
        if (x.get("error") or status >= 400) and status != code and x.get("callee") != service:
            label = f"{x['caller']} → {x['callee']} {x.get('method') or ''} {str(x.get('target') or '').split('?')[0]}"
            label = f"{' '.join(label.split())} ({status or 'error'})"
            if label not in others:
                others.append(label)
    if not others:
        return ""
    return (
        f" Aparte, en esta traza también fallan {', '.join(others[:3])}: eso no es la regla de negocio y este "
        "veredicto no lo cubre; investigalo por separado."
    )


def _missing_artifact(c: Chain) -> dict[str, str] | None:
    for st in c.get("steps") or []:
        for text in _texts(st):
            m = _MISSING.search(text)
            if m:
                short = text if len(text) <= 200 else text[:197] + "…"
                return {
                    "kind": "esperable",
                    "rule": "artefacto",
                    "text": f"{st['service']}: falta un recurso ({m.group(0)}: «{short}»). Lo que hay que hacer es "
                    "construirlo o publicarlo (una imagen sin build, un objeto sin subir), no cambiar el código que lo "
                    "pide. Si el nombre te parece raro, no lo declares bug sin ver el código que lo arma: puede ser "
                    "una convención (en Lazy, las ramas master y develop van como tags maste y develo).",
                }
    return None


def expected_signals(chain: Chain) -> list[dict[str, str]]:
    """Señales de falla esperable (o de pedido mal armado) para esta cadena; vacía si no aplica ninguna regla."""
    if not chain.get("found"):
        return []
    out = [s for s in (_user_session(chain), _business(chain), _missing_artifact(chain)) if s]
    return out
