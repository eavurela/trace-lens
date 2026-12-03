"""La cadena de una falla con lo que la traza sola no dice: patrón, deploys, hallazgos y código.

`chain.build_chain` arma el camino desde una traza. Acá se le suma, en el momento de la traza:

- **patrón** de cada llamada que falló (grafo de servicios de Tempo en Prometheus, 15 min alrededor):
  qué % de las llamadas de A a B fallaron y si falla solo este llamador o todos. Separa "A no cumple el
  contrato de B" (casi todas fallan) de "depende del dato" (pocas) y de "el problema es B" (fallan todos);
- **deploys** de los servicios del camino en las 6 h anteriores (con el commit, para leer ese código);
- **hallazgos** abiertos de esos endpoints (desde cuándo, dónde se concentran las fallas);
- **código** (code-lens): las líneas de cada frame propio de las excepciones y el handler de cada servidor
  del camino, en el commit desplegado si se conoce.

Cada parte es opcional: si una fuente no responde, la cadena sale igual con lo demás y lo dice en `gaps`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from trace_lens.call_history import SearchBody, call_history, history_signal
from trace_lens.chain import build_chain, parse_spans, signals
from trace_lens.expected import expected_signals
from trace_lens.explain import Deploy
from trace_lens.guide import guide_for
from trace_lens.signature import signature_of

log = logging.getLogger("trace_lens.chain")

GRAPH = "traces_service_graph_request"
WINDOW = "15m"
#: Se evalúa un poco después de la traza para que la ventana la incluya.
AFTER_SECONDS = 300
DEPLOY_LOOKBACK = 6 * 3600
#: Un deploy así de cerca puede explicar la falla (rollout, regresión): se marca como señal.
RECENT_DEPLOY = 30 * 60
MAX_SOURCES = 6
MAX_HANDLERS = 3
MIN_CALLS = 20

PromQuery = Callable[..., list[dict[str, Any]]]
DeploySource = Callable[[str, float, float], list[Deploy]]
CodeGet = Callable[[str, dict[str, Any]], dict[str, Any]]


def _esc(value: str) -> str:
    return re.escape(value).replace("\\", "\\\\").replace('"', '\\"')


def _num(sample: dict[str, Any]) -> float:
    try:
        n = float((sample.get("value") or [0, 0])[1])
    except (TypeError, ValueError):
        return 0.0
    return n if n == n else 0.0


def edge_queries(caller: str, callee: str, host: str) -> dict[str, str]:
    names = {callee, host} - {""}
    server = "^(" + "|".join(_esc(n) for n in sorted(names)) + ")$"
    sel = f'client="{caller}", server=~"{server}"'
    by_caller = f'server=~"{server}"'
    return {
        "calls": f"sum(increase({GRAPH}_total{{{sel}}}[{WINDOW}]))",
        "failed": f"sum(increase({GRAPH}_failed_total{{{sel}}}[{WINDOW}]))",
        "callers_calls": f"sum by (client) (increase({GRAPH}_total{{{by_caller}}}[{WINDOW}]))",
        "callers_failed": f"sum by (client) (increase({GRAPH}_failed_total{{{by_caller}}}[{WINDOW}]))",
    }


def edge_pattern(query: PromQuery, call: dict[str, Any], at: float) -> dict[str, Any]:
    q = edge_queries(call["caller"], call["callee"], call.get("host", ""))
    t = at + AFTER_SECONDS
    res = {name: query(expr, time=t) for name, expr in q.items()}
    calls = sum(_num(s) for s in res["calls"])
    failed = sum(_num(s) for s in res["failed"])
    failed_by = {s["metric"].get("client", ""): _num(s) for s in res["callers_failed"]}
    callers = sorted(
        (
            {
                "caller": s["metric"].get("client", ""),
                "calls": round(_num(s)),
                "failed_pct": round(100 * failed_by.get(s["metric"].get("client", ""), 0) / _num(s), 1)
                if _num(s)
                else 0.0,
            }
            for s in res["callers_calls"]
            if _num(s) >= 1
        ),
        key=lambda c: -c["calls"],
    )
    return {
        "caller": call["caller"],
        "callee": call["callee"],
        "window": WINDOW,
        "calls": round(calls),
        "failed": round(failed),
        "failed_pct": round(100 * failed / calls, 1) if calls else None,
        "callers": callers[:8],
    }


def unreached_queries(caller: str, method: str, code: int) -> dict[str, str]:
    """Pedidos que no llegaron (sin span del llamado): el grafo no los ve. Se cuentan desde los spans
    cliente del que llama con ese método, por código HTTP (no dicen a qué destino, pero sí cuántos)."""
    sel = f'service="{caller}", span_kind="SPAN_KIND_CLIENT"'
    if method:
        sel += f', span_name="{method}"'
    return {
        "calls": f"sum(increase(traces_spanmetrics_calls_total{{{sel}}}[{WINDOW}]))",
        "same_code": f'sum(increase(traces_spanmetrics_calls_total{{{sel}, http_status_code="{code}"}}[{WINDOW}]))',
    }


def unreached_pattern(query: PromQuery, call: dict[str, Any], at: float) -> dict[str, Any]:
    code = int(call.get("status_code") or 0)
    q = unreached_queries(call["caller"], call.get("method", ""), code)
    t = at + AFTER_SECONDS
    calls = sum(_num(s) for s in query(q["calls"], time=t))
    same = sum(_num(s) for s in query(q["same_code"], time=t))
    return {
        "caller": call["caller"],
        "callee": call["callee"],
        "window": WINDOW,
        "reached": False,
        "status_code": code,
        "client_calls": round(calls),
        "same_code": round(same),
    }


def pattern_signals(p: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    a, b = p["caller"], p["callee"]
    if p.get("reached") is False:
        if p.get("same_code"):
            out.append(
                {
                    "kind": "no_llego_cuantos",
                    "text": f"En esos {p['window']}, {a} recibió {p['same_code']} respuestas {p['status_code']} en sus "
                    f"llamadas de ese método (de {p['client_calls']}). El grafo de servicios no las cuenta porque no "
                    f"llegaron a ninguna aplicación.",
                }
            )
        return out
    pct, calls = p.get("failed_pct"), p.get("calls") or 0
    if pct is None or calls < MIN_CALLS:
        return out
    if pct >= 95:
        out.append(
            {
                "kind": "contrato",
                "text": f"Falló el {pct:g} % de las llamadas de {a} a {b} ({calls} en {p['window']}): "
                "no es un dato puntual. "
                f"{a} no está mandando lo que {b} espera, o {b} no podía responder.",
            }
        )
    elif pct < 20:
        out.append(
            {
                "kind": "puntual",
                "text": f"Falló el {pct:g} % de las llamadas de {a} a {b} ({calls} en {p['window']}): el resto anduvo, "
                "así que depende del dato o del momento.",
            }
        )
    others = [c for c in p.get("callers", []) if c["caller"] != a and c["calls"] >= 10]
    if others:
        failing_others = [c for c in others if c["failed_pct"] >= 50]
        if not failing_others and pct >= 50:
            names = ", ".join(c["caller"] for c in others[:4])
            out.append(
                {
                    "kind": "solo_este_llamador",
                    "text": f"Solo falla {a}: los demás que llaman a {b} ({names}) andan. "
                    f"El problema está en cómo {a} arma el pedido.",
                }
            )
        elif len(failing_others) == len(others) and pct >= 50:
            out.append(
                {
                    "kind": "todos_los_llamadores",
                    "text": f"Fallan todos los que llaman a {b}: el problema está en {b} o en algo de lo que depende.",
                }
            )
    return out


#: Direcciones sin trazas (IPs, hosts) que se describen por cadena.
MAX_ENTITIES = 4


class ChainService:
    def __init__(
        self,
        trace: Callable[[str], dict[str, Any]],
        query: PromQuery,
        deploys: DeploySource,
        store: Any,
        code: CodeGet | None = None,
        describe: Callable[[str, float | None], dict[str, Any]] | None = None,
        search: SearchBody | None = None,
    ) -> None:
        self._describe = describe
        self._search = search
        self._trace = trace
        self._query = query
        self._deploys = deploys
        self._store = store
        self._code = code

    def chain(self, trace_id: str, span_id: str | None = None, with_code: bool = True) -> dict[str, Any]:
        spans = parse_spans(self._trace(trace_id))
        ch = build_chain(spans, span_id)
        ch["trace_id"] = trace_id
        if not ch.get("found"):
            return ch
        gaps: list[str] = []
        sigs = signals(ch)

        # El patrón importa donde nace el error: las llamadas de arriba solo lo propagan.
        patterns = []
        failing = [c for c in ch["calls"] if c["error"]]
        for call in failing[-1:]:
            try:
                p = (edge_pattern if call["reached"] else unreached_pattern)(self._query, call, ch["at"])
            except Exception as exc:  # noqa: BLE001 - sin patrón la cadena sigue sirviendo
                gaps.append(f"patrón {call['caller']}→{call['callee']}: {type(exc).__name__}")
                continue
            patterns.append(p)
            sigs += pattern_signals(p)
        ch["patterns"] = patterns

        ch["deploys"] = self._recent_deploys(ch, sigs, gaps)
        ch["insights"] = self._insights(ch)
        for ins in ch["insights"]:
            for f in ins.get("focus") or []:
                sigs.append(
                    {
                        "kind": "dato_concentrado",
                        "text": f"En {ins['service']} {ins['endpoint']} las fallas se concentran en "
                        f"{f.get('param')}={f.get('value')} "
                        f"({round(100 * (f.get('failing_share') or 0))} % de las que fallan).",
                    }
                )
        ch["signals"] = sigs
        self._history(ch, sigs)
        # Con el historial a mano: ¿es una falla esperable (sesión vencida, regla de negocio, falta un recurso)?
        sigs.extend(expected_signals(ch))
        self._entities(ch, gaps)
        self._caller(ch, gaps)
        if with_code and self._code is not None:
            ch["code"] = self._code_of(ch, gaps)
        ch["gaps"] = gaps
        # Cómo leer esta cadena: viaja con ella, así un dato nuevo no obliga a cambiar el prompt del panel.
        ch["guide"] = guide_for(ch)
        # Qué falla es, sin los datos del pedido: el panel la usa para no investigar dos veces lo mismo.
        ch["signature"] = signature_of(ch)
        return ch

    def _history(self, ch: dict[str, Any], sigs: list[dict[str, str]]) -> None:
        """La llamada donde nace el error, en otras trazas de la última media hora: ¿falla siempre o a veces?"""
        if self._search is None:
            return
        failing = [
            c
            for c in ch["calls"] + (ch.get("origin_calls") or [])
            if c.get("callee") and (c["error"] or (c.get("status_code") or 0) >= 400)
        ]
        if not failing:
            return
        call = failing[-1] if any(c in ch["calls"] for c in failing) else failing[0]
        h = call_history(self._search, call, ch["at"])
        if h is None:
            return
        ch["call_history"] = {"caller": call["caller"], "callee": call["callee"], "method": call.get("method"), **h}
        sig = history_signal(h, call)
        if sig:
            sigs.append(sig)

    def _caller(self, ch: dict[str, Any], gaps: list[str]) -> None:
        """Si la traza arranca en un servidor (el que llamó no está trazado), quién es según su IP."""
        first = (ch.get("steps") or [{}])[0]
        address = first.get("client_address")
        if self._describe is None or first.get("kind") != "server" or not address:
            return
        try:
            got = self._describe(address, ch["at"]) or {}
            found = (got.get("entities") or [{}])[0] if "entities" in got else got
        except Exception as exc:  # noqa: BLE001
            gaps.append(f"quién es {address}: {type(exc).__name__}")
            return
        ch["caller_entity"] = {
            "address": address,
            "name": found.get("name"),
            "kind": found.get("kind"),
            "user_agent": first.get("user_agent"),
        }

    def _entities(self, ch: dict[str, Any], gaps: list[str]) -> None:
        """Lo que se llamó y no es un servicio de la traza (una IP, un host): qué es y cómo estaba (10.0.41.55 →
        mongo-participation), para que no quede como una dirección suelta."""
        if self._describe is None:
            return
        done: dict[str, dict[str, Any] | None] = {}
        for call in ch.get("origin_calls") or []:
            address = call["callee"]
            if "callee_endpoint" in call or address in ch["services"]:
                continue
            if address not in done:
                if len(done) >= MAX_ENTITIES:
                    continue
                try:
                    got = self._describe(address, ch["at"]) or {}
                    # describe_entity devuelve la entidad; la ruta /entities, una lista: se aceptan las dos.
                    found = (got.get("entities") or [{}])[0] if "entities" in got else got
                except Exception as exc:  # noqa: BLE001 - sin descripción la cadena sigue
                    gaps.append(f"qué es {address}: {type(exc).__name__}")
                    found = {}
                done[address] = (
                    {
                        "name": found.get("name"),
                        "kind": found.get("kind"),
                        "status": found.get("status"),
                        "checks": [c.get("text") for c in found.get("checks") or [] if c.get("text")],
                    }
                    if found.get("name")
                    else None
                )
            if done[address]:
                call["callee_entity"] = done[address]

    def _recent_deploys(self, ch: dict[str, Any], sigs: list[dict[str, str]], gaps: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        at = ch["at"]
        for svc in ch["services"]:
            try:
                found = self._deploys(svc, at - DEPLOY_LOOKBACK, at)
            except Exception as exc:  # noqa: BLE001
                gaps.append(f"deploys de {svc}: {type(exc).__name__}")
                continue
            if not found:
                continue
            last = max(found, key=lambda d: d.at)
            out[svc] = {k: v for k, v in asdict(last).items() if v not in ("", (), None)}
            out[svc]["minutes_before"] = round((at - last.at) / 60)
            if at - last.at <= RECENT_DEPLOY and last.kind not in ("same_code",):
                mins = round((at - last.at) / 60)
                sigs.append(
                    {
                        "kind": "deploy_reciente",
                        "text": f"{svc} tuvo un deploy {mins} min antes de esta traza"
                        + (f" ({last.kind})" if last.kind else "")
                        + (f", commit {last.commit[:10]}" if last.commit else "")
                        + ": si la falla empezó ahí, el diff es el primer sospechoso.",
                    }
                )
        return out

    def _insights(self, ch: dict[str, Any]) -> list[dict[str, Any]]:
        names = {
            (st["service"], st.get("route") and f"{st.get('method', '')} {st['route']}".strip()) for st in ch["steps"]
        }
        names |= {(st["service"], st["name"]) for st in ch["steps"]}
        out = []
        for svc in ch["services"]:
            try:
                items = self._store.insights(state="all", service=svc, since=ch["at"] - DEPLOY_LOOKBACK, limit=50)
            except Exception:  # noqa: BLE001
                continue
            for i in items:
                if (svc, i["endpoint"]) in names:
                    out.append(
                        {
                            k: i.get(k)
                            for k in (
                                "service",
                                "endpoint",
                                "kind",
                                "span_kind",
                                "importance",
                                "started_at",
                                "summary",
                                "focus",
                                "deploy",
                            )
                        }
                    )
        return out[:6]

    def _code_of(self, ch: dict[str, Any], gaps: list[str]) -> list[dict[str, Any]]:
        assert self._code is not None
        commits = {svc: d.get("commit") for svc, d in ch.get("deploys", {}).items() if d.get("commit")}
        out: list[dict[str, Any]] = []
        for st in ch["steps"]:
            for exc in st.get("exceptions", []):
                for fr in exc.get("frames", [])[:3]:
                    if sum(1 for c in out if c["what"] == "frame") >= MAX_SOURCES:
                        break
                    params = {"service": st["service"], "path": fr["path"], "line": fr["line"], "before": 8, "after": 8}
                    if commits.get(st["service"]):
                        params["commit"] = commits[st["service"]]
                    out.append(self._fetch("frame", "source", params, st, gaps, fr.get("function", "")))
        handlers = 0
        for st in reversed(ch["steps"]):
            if st["kind"] != "server" or not st.get("route") or handlers >= MAX_HANDLERS:
                continue
            handlers += 1
            params = {"service": st["service"], "endpoint": f"{st.get('method', 'GET')} {st['route']}"}
            if commits.get(st["service"]):
                params["commit"] = commits[st["service"]]
            out.append(self._fetch("handler", "handler", params, st, gaps))
        return [c for c in out if c.get("result")]

    def _fetch(
        self, what: str, path: str, params: dict[str, Any], st: dict[str, Any], gaps: list[str], function: str = ""
    ) -> dict[str, Any]:
        assert self._code is not None
        try:
            result = self._code(path, params)
        except Exception as exc:  # noqa: BLE001
            gaps.append(
                f"código {st['service']} ({params.get('path') or params.get('endpoint')}): {type(exc).__name__}"
            )
            return {"what": what}
        return {
            "what": what,
            "service": st["service"],
            "span_id": st["span_id"],
            "function": function,
            "result": result,
        }
