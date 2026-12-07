import pytest
from fastapi.testclient import TestClient

from trace_lens.api import create_app
from trace_lens.legacy import LegacyJob, LegacyStore, legacy_query, summarize
from trace_lens.store import Store


def _span(service, port, key="server.port"):
    return {
        "attributes": [
            {"key": "service.name", "value": {"stringValue": service}},
            {"key": key, "value": {"stringValue": str(port)}},
        ]
    }


BODY = {
    "traces": [
        {"spanSets": [{"matched": 10, "spans": [_span("back-owner", 3005), _span("back-owner", 3016)]}]},
        {"spanSets": [{"matched": 3, "spans": [_span("back-nodeapi", 3005, "net.peer.port")]}]},
        {"spanSet": {"matched": 1, "spans": [_span("back-owner", 3005)]}},
        {"spanSets": [{"matched": 2, "spans": [{"attributes": []}]}]},
    ]
}


def test_la_consulta_junta_los_hosts_y_pide_servicio_y_puerto():
    q = legacy_query(["msprod.internal-utn.org", "10.0.62.228"])
    assert q.startswith("{kind=client && (")
    assert 'span.server.address="msprod.internal-utn.org"' in q and 'span.net.peer.ip="10.0.62.228"' in q
    assert q.endswith("| select(resource.service.name, span.server.port, span.net.peer.port)")


def test_la_consulta_rechaza_direcciones_raras():
    with pytest.raises(ValueError):
        legacy_query(['x" || true'])
    with pytest.raises(ValueError):
        legacy_query([])


def test_resume_por_servicio_y_puerto_repartiendo_el_total():
    rows = {(r["service"], r["port"]): r for r in summarize(BODY)}
    assert rows[("back-owner", 3005)] == {"service": "back-owner", "port": 3005, "calls": 6, "traces": 2}
    assert rows[("back-owner", 3016)]["calls"] == 5
    assert rows[("back-nodeapi", 3005)] == {"service": "back-nodeapi", "port": 3005, "calls": 3, "traces": 1}
    assert len(rows) == 3


class _Tempo:
    def __init__(self, body):
        self.body, self.calls = body, []

    def search_body(self, query, start, end, limit, spss=5):
        self.calls.append((start, end, limit, spss))
        return self.body


def test_la_corrida_guarda_y_el_trafico_junta_por_puerto():
    store = LegacyStore(":memory:")
    tempo = _Tempo(BODY)
    job = LegacyJob(store, tempo, ["msprod.internal-utn.org"], limit=4)
    stats = job.run(900, now=10_000)
    assert stats == {"traces": 4, "truncated": True, "pairs": 3}
    assert tempo.calls == [(9_100, 10_000, 4, 20)]
    job.run(900, now=10_900)
    out = store.traffic(since=0)
    assert out["runs"] == 2 and out["truncated_runs"] == 2 and out["last_run"] == 10_900
    p3005 = out["ports"][0]
    assert p3005["port"] == 3005 and p3005["calls"] == 18 and p3005["last_seen"] == 10_900
    assert [c["service"] for c in p3005["callers"]] == ["back-owner", "back-nodeapi"]
    assert store.traffic(since=20_000)["ports"] == []
    store.prune(10_500)
    assert store.traffic(since=0)["runs"] == 1


def test_endpoint_de_trafico():
    store = LegacyStore(":memory:")
    store.save(1.0, 900, [{"service": "a", "port": 3005, "calls": 2, "traces": 1}], 1, False)
    client = TestClient(create_app(Store(":memory:"), legacy=store))
    body = client.get("/legacy/traffic", params={"hours": 24}).json()
    assert body["hours"] == 24 and "ports" in body
    assert client.get("/legacy/traffic", params={"hours": 0}).status_code == 422
    assert TestClient(create_app(Store(":memory:"))).get("/legacy/traffic").status_code == 503
