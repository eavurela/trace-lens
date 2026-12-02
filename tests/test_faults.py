"""Registro de fallas: una fila por firma, con cuándo apareció, cuántas veces, su riesgo, su estado (editable) y
las investigaciones hechas. Base de la pantalla Fallas y, más adelante, del ticket de Jira."""

from __future__ import annotations

import pytest

from trace_lens.faults import STATUSES, FaultStore, risk_of

SIG = {
    "key": "7536d9e828998e01",
    "text": "back-owner /api/:entity/:id · 502 · front-owner → back-owner GET /api/participation-teacher/totals 502",
    "parts": {"origin": "back-owner /api/:entity/:id"},
}


def _chain(at=1_796_000_000.0, entry=502, trace="a" * 32, failed=3, ok=97, target="/api/participation-teacher/totals"):
    return {
        "found": True,
        "trace_id": trace,
        "at": at,
        "services": ["front-owner", "back-owner", "ms-participation"],
        "signature": SIG,
        "steps": [{"service": "front-owner", "kind": "server", "status_code": entry}],
        "calls": [{"caller": "front-owner", "callee": "back-owner", "method": "GET", "target": target, "error": True}],
        "call_history": {"failed": failed, "ok": ok, "window_min": 30},
        "deploys": {},
    }


@pytest.fixture
def store(tmp_path):
    return FaultStore(str(tmp_path / "faults.db"))


def test_registra_y_cuenta_apariciones(store) -> None:
    store.observe(_chain(trace="a" * 32))
    store.observe(_chain(at=1_796_000_600.0, trace="b" * 32))
    store.observe(_chain(at=1_796_000_900.0, trace="b" * 32))  # misma traza: no suma
    f = store.get(SIG["key"])
    assert f["seen"] == 2 and f["status"] == "abierta"
    assert f["first_seen"] == 1_796_000_000.0 and f["last_seen"] == 1_796_000_600.0
    assert f["sample_traces"] == ["b" * 32, "a" * 32]
    assert f["services"] == ["front-owner", "back-owner", "ms-participation"]
    assert f["risk"]["level"] in ("alta", "media", "baja")


def test_estado_editable_y_se_reabre_si_vuelve(store) -> None:
    store.observe(_chain())
    store.set_status(SIG["key"], "resuelta", by="ana", note="arreglado en participation", at=1_796_001_000.0)
    f = store.get(SIG["key"])
    assert (f["status"], f["status_by"], f["status_note"]) == ("resuelta", "ana", "arreglado en participation")
    store.observe(_chain(at=1_796_002_000.0, trace="c" * 32))
    f = store.get(SIG["key"])
    assert f["status"] == "abierta" and "volvió a aparecer" in f["status_note"]
    store.set_status(SIG["key"], "esperable", by="ana", at=1_796_003_000.0)
    store.observe(_chain(at=1_796_004_000.0, trace="d" * 32))
    assert store.get(SIG["key"])["status"] == "esperable", "esperable o ruido no se reabren solos"
    with pytest.raises(ValueError):
        store.set_status(SIG["key"], "borrada", by="ana")
    assert "abierta" in STATUSES


def test_investigaciones_y_lista(store) -> None:
    store.observe(_chain())
    store.add_analysis(
        SIG["key"],
        investigation_id="inv1",
        trace_id="a" * 32,
        model="Claude Sonnet 5.5",
        cost_usd=0.07,
        answer="### Dónde explota\nback-owner …\n### Dónde se origina\nms-participation participationTeacher.js:209",
        created_at=1_796_000_100.0,
    )
    f = store.get(SIG["key"])
    assert f["analyses"][0]["investigation_id"] == "inv1" and f["analyses"][0]["archived"] is False
    assert "participationTeacher.js:209" in f["analyses"][0]["answer"]
    rows = store.list(service="ms-participation", status="abierta")
    assert [r["key"] for r in rows] == [SIG["key"]] and rows[0]["analyses_count"] == 1
    assert store.list(status="resuelta") == []
    assert store.get("0" * 16) is None


def test_riesgo() -> None:
    alta = risk_of(_chain(entry=502, failed=40, ok=60, target="/api/payment/successful-operation"))
    assert alta["level"] == "alta" and any("usuario" in r for r in alta["reasons"])
    assert any("pago" in r for r in alta["reasons"])
    baja = risk_of(_chain(entry=200, failed=1, ok=500))
    assert baja["level"] == "baja" and any("no le llegó" in r for r in baja["reasons"])


def test_api_de_fallas(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from trace_lens.api import create_app
    from trace_lens.store import Store

    class Chainer:
        def chain(self, trace_id, span, code):
            return _chain(trace=trace_id)

    faults = FaultStore(str(tmp_path / "f.db"))
    client = TestClient(create_app(Store(":memory:"), chainer=Chainer(), faults=faults))
    assert client.get(f"/traces/{'a' * 32}/chain").status_code == 200
    rows = client.get("/faults", params={"status": "abierta"}).json()["faults"]
    assert rows[0]["key"] == SIG["key"]
    r = client.patch(f"/faults/{SIG['key']}", json={"status": "esperable", "by": "ana"})
    assert r.status_code == 200 and r.json()["status"] == "esperable"
    assert client.patch(f"/faults/{SIG['key']}", json={"status": "x", "by": "ana"}).status_code == 422
    body = {"investigation_id": "inv1", "trace_id": "a" * 32, "answer": "texto", "created_at": 1_796_000_100.0}
    assert client.post(f"/faults/{SIG['key']}/analysis", json=body).status_code == 200
    assert client.post(f"/faults/{'0' * 16}/analysis", json=body).status_code == 404
    assert client.get(f"/faults/{SIG['key']}").json()["analyses"][0]["investigation_id"] == "inv1"
