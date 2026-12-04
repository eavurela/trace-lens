"""El ticket de Jira de una falla: lo arma trace-lens, que tiene los datos; Lazy lo crea con su cuenta de Jira.

Tiene dos partes:
- para la persona: veredicto, qué pasa, cuánto pasa, riesgo, contexto, trazas de ejemplo y el análisis de IA;
- "Para tu agente": un bloque para copiar entero en el agente de código del dev. Empieza con un prompt que
  pide verificar el reporte contra el código antes de tocar nada (el análisis es una hipótesis, no un
  veredicto) y sigue con los datos y el análisis. Es una segunda verificación, independiente de la primera.

El prompt vive acá, como la guía de la cadena: si se mejora, mejora en todos los tickets nuevos.
"""

from __future__ import annotations

import re
import time
from typing import Any

PRIORITY = {"alta": "High", "media": "Medium", "baja": "Low"}
LABELS = ["trace-lens", "falla-produccion"]
#: Cuánto guarda Tempo las trazas (block_retention de PROD_INFRA modules/tempo): después el link no abre.
RETENTION = "7 días"
_VERDICT = re.compile(r"^\**\s*Veredicto\s*:?\**\s*:?\s*(.+)$", re.IGNORECASE | re.MULTILINE)

AGENT_PROMPT = """Sos el agente de código del repo {repos}. Abajo va el reporte de una falla de producción, armado
automáticamente con trazas (trace-lens) y una IA. No lo tomes como cierto: es una hipótesis. Verificalo
contra el código antes de cambiar nada.

1. Revisá cada afirmación del análisis en el código desplegado ({commits}) y en el actual: ¿existe ese
   archivo y esa línea?, ¿hace lo que dice? Marcá cada una como confirmada, refutada o no verificable, con
   la evidencia (archivo:línea).
2. Con lo confirmado, explicá por qué ocurre la falla. Si llegás a otra causa, decilo y mostrá por qué.
3. Decidí si hay que cambiar código en este repo. Puede ser esperable (sesión vencida, regla de negocio),
   estar en otro servicio o ser de infraestructura: en ese caso decilo y no cambies nada.
4. Si hay que cambiarlo: proponé el cambio mínimo, un test que reproduzca la falla (falla antes y pasa
   después) y cómo confirmar en producción que dejó de pasar (la llamada que falla y la firma {key}).
5. No hagas commit ni cambies nada fuera de esto sin que el dev lo revise."""


def _when(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "?"


def _origin_service(fault: dict[str, Any]) -> str:
    origin = str((fault.get("parts") or {}).get("origin") or "").split(" ")[0]
    return origin or next(iter(fault.get("services") or []), "?")


def summary_of(fault: dict[str, Any]) -> str:
    parts = fault.get("parts") or {}
    bits = [f"[{_origin_service(fault)}]"]
    if parts.get("call"):
        bits.append(str(parts["call"]))
    elif parts.get("origin"):
        bits.append(f"{parts['origin']} {parts.get('status') or ''}".strip())
    if parts.get("error"):
        bits.append(f"— {parts['error']}")
    return " ".join(bits)[:250]


def _verdict(answer: str) -> str:
    m = _VERDICT.search(answer or "")
    return m.group(1).strip(" *") if m else ""


def _occurrence(fault: dict[str, Any]) -> list[str]:
    h = fault.get("history") or {}
    since, until = _when(fault.get("first_seen")), _when(fault.get("last_seen"))
    lines = [f"- {fault.get('seen', 0)} trazas registradas, de {since} a {until}."]
    if (h.get("failed") or 0) + (h.get("ok") or 0):
        lines.append(
            f"- La misma llamada en otras trazas: falló {h.get('failed', 0)} y anduvo {h.get('ok', 0)} "
            f"en {h.get('window_min', 30)} min (muestra)."
        )
    return lines


def _context(fault: dict[str, Any]) -> list[str]:
    ctx = fault.get("context") or {}
    parts = fault.get("parts") or {}
    entry = ctx.get("entry") or {}
    lines = []
    if entry.get("service"):
        lines.append(
            f"- Pedido de entrada: {entry['service']} {entry.get('name') or ''} → {entry.get('status_code')}".rstrip()
        )
    if parts.get("origin"):
        lines.append(f"- Donde nace: {parts['origin']} ({parts.get('status')})")
    if parts.get("call"):
        lines.append(f"- Llamada que falla: {parts['call']}")
    if parts.get("error"):
        lines.append(f"- Error: {parts['error']}")
    lines.append(f"- Servicios de la traza: {', '.join(fault.get('services') or [])}")
    for svc, code in (ctx.get("code") or {}).items():
        lines.append(f"- {svc}: repo {code.get('repo')}, commit desplegado {str(code.get('commit') or '?')[:12]}")
    for svc, d in (ctx.get("deploys") or {}).items():
        lines.append(
            f"- Deploy de {svc} {d.get('minutes_before')} min antes ({d.get('kind') or d.get('status') or ''})"
        )
    return lines


def _signals(fault: dict[str, Any]) -> list[str]:
    return [f"- [{s.get('kind')}] {s.get('text')}" for s in (fault.get("context") or {}).get("signals") or []]


def build_ticket(fault: dict[str, Any], *, trace_link: str = "", created_by: str = "") -> dict[str, Any]:
    """Título, prioridad, etiquetas y descripción (markdown) del ticket de una falla."""
    risk = fault.get("risk") or {}
    analyses = fault.get("analyses") or []
    last = analyses[0] if analyses else None
    answer = (last or {}).get("answer") or ""
    code = (fault.get("context") or {}).get("code") or {}
    traces = fault.get("sample_traces") or []

    def url(t: str) -> str:
        return trace_link.replace("{trace}", t) if trace_link else ""

    def link(t: str) -> str:
        return f"[{t}]({url(t)})" if trace_link else f"`{t}`"

    # Caso testigo: la traza que investigó la IA (o la más reciente si no se investigó). La persona la abre
    # en front-infra para revisar el detalle: cascada, logs, la cadena del error.
    witness = (last or {}).get("trace_id") or (traces[0] if traces else "")  # la primera es la más reciente
    examples = [t for t in traces if t != witness]

    human: list[str] = []
    verdict = _verdict(answer)
    if verdict:
        human += [f"**Veredicto de la IA (a verificar):** {verdict}", ""]
    if witness:
        why = "La traza que analizó la IA." if (last or {}).get("trace_id") else "La traza más reciente de esta falla."
        human += [
            "## Caso testigo",
            f"- {link(witness)}",
            f"  {why} Abrila en front-infra para ver el detalle (cascada, logs y la cadena del error);"
            f" Tempo la guarda {RETENTION}.",
            "",
        ]
    human += ["## Qué pasa", fault.get("text") or "", ""]
    human += ["## Cuánto pasa", *_occurrence(fault), ""]
    human += [f"## Riesgo: {risk.get('level', '?')}", *[f"- {r}" for r in risk.get("reasons") or []], ""]
    human += ["## Contexto", *_context(fault), ""]
    if _signals(fault):
        human += ["## Señales de trace-lens", *_signals(fault), ""]
    if examples:
        title = "## Otras trazas de ejemplo" if witness else "## Trazas de ejemplo"
        human += [title, *[f"- {link(t)}" for t in examples], ""]
    if last:
        human += [
            f"## Análisis de IA ({_when(last.get('created_at'))}, {last.get('model') or 'IA'}): hipótesis a verificar",
            answer,
            "",
        ]
    else:
        human += ["## Análisis de IA", "Todavía no se investigó con IA.", ""]

    agent_prompt = AGENT_PROMPT.format(
        repos=", ".join(sorted({c["repo"] for c in code.values() if c.get("repo")})) or "del servicio que falla",
        commits=", ".join(f"{svc} {str(c.get('commit') or '?')[:12]}" for svc, c in code.items()) or "el desplegado",
        key=fault["key"],
    )
    agent = [
        agent_prompt,
        "",
        "## Datos de la falla (trace-lens)",
        f"Firma: {fault['key']}",
        *_context(fault),
        *_occurrence(fault),
        f"- Riesgo {risk.get('level', '?')}: {'; '.join(risk.get('reasons') or [])}",
        *_signals(fault),
        *([f"- Caso testigo: {url(witness) or witness}"] if witness else []),
        f"- Trazas de ejemplo: {', '.join(examples) or '(solo el caso testigo)'}",
        "",
        "## Análisis previo (hipótesis a verificar)",
        answer or "(no hay: investigá desde los datos)",
    ]
    footer = f"Creado desde front-infra (trace-lens) por {created_by}." if created_by else "Creado desde trace-lens."
    description = "\n".join(
        [
            *human,
            "## Para tu agente",
            "Copiá el bloque entero en el agente de código: trae el prompt para verificar el problema, los datos y el "
            "análisis.",
            "```",
            "\n".join(agent).replace("```", "'''"),
            "```",
            "",
            f"_{footer} Firma {fault['key']}._",
        ]
    )
    return {
        "summary": summary_of(fault),
        "priority": PRIORITY.get(risk.get("level", ""), "Medium"),
        "labels": LABELS,
        "description": description,
    }
