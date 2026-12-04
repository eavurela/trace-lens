import time
import urllib.error

from fastapi.testclient import TestClient

from trace_lens.api import create_app
from trace_lens.store import Store


def insight(key="error_rate|svc-a|GET /x", service="svc-a"):
    kind, svc, ep = key.split("|")
    return {
        "key": key,
        "kind": kind,
        "service": svc,
        "endpoint": ep,
        "severity": "media",
        "value": 0.1,
        "baseline": 0.0,
        "new": 1,
        "started_at": None,
        "detected_at": 9e9,
        "last_seen": 9e9,
        "explained_at": 9e9,
        "causes": [],
        "deploy": None,
        "summary": "texto",
    }


def test_insights_filter_by_service_and_reject_weird_names():
    store = Store(":memory:")
    store.save(insight())
    store.save(insight(key="latency|svc-b|GET /y"))
    client = TestClient(create_app(store, lambda: {"detector": {"last_error": None}}))
    assert client.get("/insights").json()["total"] == 2
    body = client.get("/insights", params={"service": "svc-b"}).json()
    assert [i["service"] for i in body["insights"]] == ["svc-b"]
    assert body["insights"][0]["search"]["errorsOnly"] is False
    assert client.get("/insights", params={"service": 'a"b'}).status_code == 422
    assert client.get("/health").json()["counts"] == {"active": 2}


def test_examine_validates_and_passes_the_window_to_the_examiner():
    calls = []

    def examiner(svc, ep, kind, start, end, limit, route=None):
        calls.append((svc, ep, kind, round(end - start), limit, route))
        return {"route": "/a/{id}", "focus": []}

    client = TestClient(create_app(Store(":memory:"), examiner=examiner))
    r = client.get("/examine", params={"service": "svc-a", "endpoint": "GET /a/{id}", "minutes": 30})
    assert r.status_code == 200 and r.json()["route"] == "/a/{id}"
    assert calls == [("svc-a", "GET /a/{id}", "server", 1800, 100, None)]
    r = client.get("/examine", params={"service": "svc-a", "endpoint": "PUT", "route": "/a/{id}/b"})
    assert r.status_code == 200 and calls[-1][-1] == "/a/{id}/b"
    assert client.get("/examine", params={"service": "s", "endpoint": "PUT", "route": '/a"b'}).status_code == 422
    assert (
        client.get("/examine", params={"service": "svc-a", "endpoint": "x", "kind": "internal"}).status_code
        == 422
    )
    assert client.get("/examine", params={"service": 'a"b', "endpoint": "x"}).status_code == 422


def test_examine_without_tempo_says_so():
    client = TestClient(create_app(Store(":memory:")))
    assert client.get("/examine", params={"service": "s", "endpoint": "e"}).status_code == 503


def test_callers_responde_y_valida_la_direccion():
    calls = []

    def caller(address, start, end, limit):
        calls.append((address, round(end - start), limit))
        return {"address": address, "callers": [{"service": "back-nodeapi", "traces": 3, "calls": 9}]}

    client = TestClient(create_app(Store(":memory:"), caller=caller))
    ok = client.get("/callers", params={"address": "10.0.58.19", "minutes": 30})
    assert ok.status_code == 200
    assert ok.json()["callers"][0]["service"] == "back-nodeapi"
    assert calls == [("10.0.58.19", 1800, 200)]
    assert client.get("/callers", params={"address": '10.0.0.1" || true'}).status_code == 422
    assert TestClient(create_app(Store(":memory:"))).get("/callers", params={"address": "x"}).status_code == 503


def test_entities_describe_cada_direccion_y_una_que_falla_no_tumba_a_las_otras():
    seen = []

    def describer(address, at):
        seen.append(at)
        if address == "10.0.0.9":
            raise OSError("stack-lens caído")
        return {"address": address, "known": True, "kind": "mongodb", "status": "ok"}

    client = TestClient(create_app(Store(":memory:"), describer=describer))
    body = client.get("/entities", params=[("address", "10.0.41.55"), ("address", "10.0.0.9")]).json()
    assert [(e["address"], e["status"], e.get("error")) for e in body["entities"]] == [
        ("10.0.41.55", "ok", None),
        ("10.0.0.9", "unknown", "OSError"),
    ]
    assert client.get("/entities", params={"address": "x y"}).status_code == 422
    when = time.time() - 3600
    assert client.get("/entities", params={"address": "10.0.41.55", "at": when}).status_code == 200
    assert seen[-1] == when
    assert client.get("/entities", params={"address": "10.0.41.55", "at": time.time() - 40 * 86400}).status_code == 422
    assert TestClient(create_app(Store(":memory:"))).get("/entities", params={"address": "x"}).status_code == 503


def test_fanout_recibe_varias_direcciones_y_las_valida():
    calls = []

    def fanner(addresses, start, end, limit):
        calls.append((addresses, round(end - start), limit))
        return {"addresses": addresses, "by_root": []}

    client = TestClient(create_app(Store(":memory:"), fanner=fanner))
    ok = client.get("/fanout", params=[("address", "10.0.58.19"), ("address", "10.0.54.20")])
    assert ok.status_code == 200
    assert calls == [(["10.0.58.19", "10.0.54.20"], 3600, 300)]
    assert client.get("/fanout", params={"address": '10.0.0.1" || true'}).status_code == 422
    assert client.get("/fanout").status_code == 422


class _FakeMongo:
    def __init__(self):
        self.calls = []

    def sources(self):
        return [{"id": "participation_db", "name": "Mongo Participation", "labels": {}}]

    def source_ids(self):
        return {"participation_db"}

    def slow(self, source, minutes, limit, traces=False):
        self.calls.append(("slow", source, minutes, limit, traces))
        return {"source": source, "events": []}

    def for_spans(self, spans):
        self.calls.append(("spans", [s["key"] for s in spans]))
        return {"matches": {}, "without_source": []}

    def traces(self, ns, timestamp, duration_ms):
        self.calls.append(("traces", ns, duration_ms))
        return {"traces": []}


def test_mongo_valida_coleccion_fuente_y_spans():
    fake = _FakeMongo()
    client = TestClient(create_app(Store(":memory:"), mongo=fake))
    assert client.get("/mongo/sources").json()["sources"] == [{"id": "participation_db", "name": "Mongo Participation"}]
    assert client.get("/mongo/slow", params={"source": "participation_db"}).status_code == 200
    assert client.get("/mongo/slow", params={"source": "otra"}).status_code == 404
    span = {"key": "a", "address": "10.0.41.55", "ns": "participation_db.participations", "start_ms": 1, "end_ms": 2}
    assert client.post("/mongo/spans", json={"spans": [span]}).status_code == 200
    assert client.post("/mongo/spans", json={"spans": [{**span, "address": "x y"}]}).status_code == 422
    assert client.post("/mongo/spans", json={"spans": [{**span, "ns": 'a" || b'}]}).status_code == 422
    ok = client.get(
        "/mongo/traces",
        params={"ns": "participation_db.participations", "timestamp": "2026-11-24T14:29:30Z", "duration_ms": 24620},
    )
    assert ok.status_code == 200
    bad = {"ns": "sin-punto", "timestamp": "x", "duration_ms": 1}
    assert client.get("/mongo/traces", params=bad).status_code == 422
    assert ("spans", ["a"]) in fake.calls
    # La lista no busca trazas salvo que se pida (la pantalla las busca de a una).
    assert ("slow", "participation_db", 60, 30, False) in fake.calls
    assert TestClient(create_app(Store(":memory:"))).get("/mongo/sources").status_code == 503


def test_mongo_origins_valida_la_clave_y_no_tumba_por_una_que_falla():
    def originer(ip, db, at, port=None):
        if ip == "10.0.0.2":
            raise OSError("stack-lens")
        return {"service": "ms-learningproposal", "candidates": ["ms-learningproposal"], "how": "unico"}

    client = TestClient(create_app(Store(":memory:"), originer=originer))
    keys = ["10.0.60.121|lp_db.lps|1795700000", "10.0.0.2|lp_db.lps|1795700000"]
    ok = client.get("/mongo/origins", params={"key": keys})
    assert ok.status_code == 200
    got = ok.json()["origins"]
    assert got[0]["service"] == "ms-learningproposal"
    assert got[1]["service"] is None and got[1]["error"] == "OSError"
    assert client.get("/mongo/origins", params={"key": 'x" || y|lp_db.lps|1795700000'}).status_code == 422
    assert TestClient(create_app(Store(":memory:"))).get(
        "/mongo/origins", params={"key": "10.0.60.121|lp_db.lps|1795700000"}
    ).status_code == 503


def test_clusters_pasa_a_stack_lens_solo_lo_permitido():
    calls = []

    def stack_get(path, params):
        calls.append((path, params))
        if "nada" in path:
            raise urllib.error.HTTPError(path, 404, "not found", {}, None)
        return {"ok": True}

    client = TestClient(create_app(Store(":memory:"), stack_get=stack_get))
    assert client.get("/clusters").status_code == 200
    assert client.get("/clusters/prod-cluster/nodes").json() == {"ok": True}
    assert client.get("/clusters/prod-cluster/overview").status_code == 200
    assert calls == [
        ("/ecs/clusters", {}),
        ("/ecs/clusters/prod-cluster/nodes", {}),
        ("/ecs/clusters/prod-cluster/overview", {"hours": 1}),
    ]
    assert client.get("/clusters/nada/nodes").status_code == 404
    assert client.get("/clusters/prod%20x/nodes").status_code == 422
    assert TestClient(create_app(Store(":memory:"))).get("/clusters").status_code == 503


def test_mongo_origins_acepta_el_puerto_de_la_vpn():
    seen = []

    def originer(ip, ns, at, port=None):
        seen.append((ip, port))
        return {"service": None, "candidates": [], "how": "vpn", "user": "ana"}

    client = TestClient(create_app(Store(":memory:"), originer=originer))
    ok = client.get("/mongo/origins", params={"key": "10.0.11.95:48406|lp_db.lps|1795700000"})
    assert ok.status_code == 200 and ok.json()["origins"][0]["user"] == "ana"
    assert seen == [("10.0.11.95", 48406)]


def test_lecturas_del_asistente_de_lazy_pasan_a_stack_lens() -> None:
    """El asistente de Lazy (front-infra) busca variables y resuelve hosts por la URL de trace-lens."""
    calls = []

    def stack_get(path, params):
        calls.append((path, params))
        return {"ok": True}

    client = TestClient(create_app(Store(":memory:"), stack_get=stack_get))
    assert client.get("/assistant/env-search", params={"name": "API", "contains": "orq"}).json() == {"ok": True}
    assert client.get("/assistant/domain/orq.prod.internal.example").status_code == 200
    assert calls == [
        ("/env-search", {"name": "API", "contains": "orq", "env": "prod"}),
        ("/domain/orq.prod.internal.example", {}),
    ]
    assert client.get("/assistant/env-search", params={"name": "A B"}).status_code == 422
    assert client.get("/assistant/env-search", params={"name": "API", "env": "qa"}).status_code == 422
    assert client.get("/assistant/domain/a b").status_code == 422
