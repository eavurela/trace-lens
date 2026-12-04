"""Ticket de Jira de una falla: todo el dato para la persona y un bloque «Para tu agente» con un prompt que
pide verificar el reporte contra el código (segunda verificación, no creerle al ticket)."""

from __future__ import annotations

from trace_lens.faults import FaultStore, context_of
from trace_lens.ticket import build_ticket, summary_of

KEY = "7536d9e828998e01"
TRACE = "a" * 32


def _chain():
    return {
        "found": True,
        "trace_id": TRACE,
        "at": 1_796_000_000.0,
        "services": ["front-owner", "back-owner", "ms-participation"],
        "signature": {
            "key": KEY,
            "text": "back-owner GET /api/:entity/:id · 502 · front-owner → back-owner GET /totals 502",
            "parts": {
                "origin": "back-owner GET /api/:entity/:id",
                "status": 502,
                "call": "front-owner → back-owner GET /totals 502",
                "error": "Unexpected end of JSON input",
            },
        },
        "steps": [{"service": "front-owner", "name": "GET /api/:entity/:id", "status_code": 502}],
        "calls": [],
        "signals": [
            {"kind": "falla_despues", "text": "back-owner devolvió 502, pero todo lo que llamó respondió bien"}
        ],
        "call_history": {"failed": 9, "ok": 30, "window_min": 30},
        "deploys": {"ms-participation": {"kind": "same_code", "status": "succeeded", "minutes_before": 341}},
        "code": [
            {
                "service": "back-owner",
                "result": {
                    "repo": "orchestrator/owner-orchestrator",
                    "commit": {"sha": "4593c9ad21dfd435", "date": "x"},
                },
            }
        ],
    }


def _fault(tmp_path, analysis=True):
    store = FaultStore(str(tmp_path / "f.db"))
    store.observe(_chain())
    if analysis:
        store.add_analysis(
            KEY,
            investigation_id="inv1",
            trace_id=TRACE,
            model="Claude Sonnet 5.5",
            cost_usd=0.07,
            answer="Veredicto: bug en ms-participation\n\n### Dónde se origina\n"
            "participationTeacher.js:209\n```js\nx\n```",
            created_at=1_796_000_100.0,
        )
    return store


def test_contexto_chico_con_repo_commit_y_deploys() -> None:
    ctx = context_of(_chain())
    assert ctx["code"]["back-owner"] == {
        "repo": "orchestrator/owner-orchestrator",
        "commit": "4593c9ad21dfd435",
        "commit_date": "x",
    }
    assert ctx["deploys"]["ms-participation"]["minutes_before"] == 341
    assert ctx["entry"]["status_code"] == 502 and ctx["signals"][0]["kind"] == "falla_despues"


def test_ticket_completo(tmp_path) -> None:
    fault = _fault(tmp_path).get(KEY)
    t = build_ticket(fault, trace_link="https://front.example/traces?trace={trace}", created_by="Ana")
    assert t["summary"].startswith("[back-owner] front-owner → back-owner GET /totals 502")
    assert t["priority"] == "High" or t["priority"] in ("Medium", "Low")
    assert "trace-lens" in t["labels"]
    d = t["description"]
    assert "**Veredicto de la IA (a verificar):** bug en ms-participation" in d
    assert "falló 9 y anduvo 30" in d and "Riesgo" in d
    assert f"https://front.example/traces?trace={TRACE}" in d
    assert "orchestrator/owner-orchestrator" in d and "4593c9ad21df" in d
    assert "Deploy de ms-participation 341 min antes" in d
    assert "Creado desde front-infra (trace-lens) por Ana" in d


def test_caso_testigo_es_la_traza_que_investigo_la_ia(tmp_path) -> None:
    store = _fault(tmp_path)
    other = "b" * 32
    store.observe({**_chain(), "trace_id": other, "at": 1_796_000_050.0})
    d = build_ticket(store.get(KEY), trace_link="https://front.example/t?trace={trace}")["description"]
    testigo = d.split("## Caso testigo", 1)[1].split("##", 1)[0]
    assert f"https://front.example/t?trace={TRACE}" in testigo, "la que analizó la IA, no la última"
    assert d.index("## Caso testigo") < d.index("## Qué pasa"), "va arriba: es lo primero que se revisa"
    ejemplos = d.split("## Otras trazas de ejemplo", 1)[1].split("##", 1)[0]
    assert TRACE not in ejemplos and other in ejemplos, "no se repite entre los ejemplos"
    agente = d.split("## Para tu agente", 1)[1]
    assert f"Caso testigo: https://front.example/t?trace={TRACE}" in agente


def test_sin_analisis_el_testigo_es_la_traza_mas_reciente(tmp_path) -> None:
    d = build_ticket(_fault(tmp_path, analysis=False).get(KEY), trace_link="https://f.example/?trace={trace}")["description"]
    assert f"https://f.example/?trace={TRACE}" in d.split("## Caso testigo", 1)[1].split("##", 1)[0]
    sin_link = build_ticket(_fault(tmp_path, analysis=False).get(KEY))["description"]
    assert f"`{TRACE}`" in sin_link.split("## Caso testigo", 1)[1]


def test_bloque_para_el_agente_pide_verificar(tmp_path) -> None:
    d = build_ticket(_fault(tmp_path).get(KEY))["description"]
    block = d.split("## Para tu agente", 1)[1]
    fence = block.split("```", 2)[1]
    assert "No lo tomes como cierto: es una hipótesis" in fence
    assert "confirmada, refutada o no verificable" in fence
    assert "no cambies nada" in fence, "deja la puerta de 'no hay que arreglar nada'"
    assert "orchestrator/owner-orchestrator" in fence and KEY in fence
    assert "participationTeacher.js:209" in fence, "trae el análisis previo"
    assert "```js" not in fence, "un bloque de código del análisis no corta el bloque del agente"


def test_sin_investigacion(tmp_path) -> None:
    d = build_ticket(_fault(tmp_path, analysis=False).get(KEY))["description"]
    assert "Todavía no se investigó con IA" in d and "investigá desde los datos" in d


def test_summary_sin_llamada() -> None:
    f = {"key": KEY, "parts": {"origin": "ms-auth POST /token", "status": 500, "error": "boom"}, "services": []}
    assert summary_of(f) == "[ms-auth] ms-auth POST /token 500 — boom"


def test_api_del_ticket(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from trace_lens.api import create_app
    from trace_lens.store import Store

    store = _fault(tmp_path)
    client = TestClient(create_app(Store(":memory:"), faults=store))
    r = client.get(f"/faults/{KEY}/ticket", params={"trace_link": "https://f.example/t/{trace}", "by": "Ana"})
    assert r.status_code == 200 and r.json()["existing"] is None and "Para tu agente" in r.json()["description"]
    assert client.get(f"/faults/{KEY}/ticket", params={"trace_link": "javascript:alert(1)"}).status_code == 422
    body = {"key": "SOFI-123", "url": "https://fepp.atlassian.net/browse/SOFI-123", "project": "SOFI", "by": "Ana"}
    got = client.put(f"/faults/{KEY}/ticket", json=body).json()
    assert got["ticket"]["key"] == "SOFI-123" and got["ticket"]["at"] > 0
    assert client.get(f"/faults/{KEY}/ticket").json()["existing"]["key"] == "SOFI-123"
    bad = {**body, "url": "https://evil.example/x"}
    assert client.put(f"/faults/{KEY}/ticket", json=bad).status_code == 422
    assert client.put(f"/faults/{'0' * 16}/ticket", json=body).status_code == 404
    assert store.pending_faults() == [KEY], "el ticket se archiva con la falla"
