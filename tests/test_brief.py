from __future__ import annotations

from typing import Any

from trace_lens.anatomy_job import AnatomyJob, pick_endpoints, slow_query
from trace_lens.anatomy_store import AnatomyStore
from trace_lens.brief import BriefService, compare_anatomy
from trace_lens.deps_graph import service_dependencies
from trace_lens.detect import EndpointStats
from trace_lens.explain import Deploy
from trace_lens.store import Store

NOW = 1_800_000_000.0


def _st(service: str, endpoint: str, calls: float, p95: float, base: float | None = None) -> EndpointStats:
    return EndpointStats(service, endpoint, calls, 0.0, p95, calls, 0.0, base, calls)


def test_pick_endpoints_by_weight_plus_the_flagged_ones() -> None:
    stats = [
        _st("a", "GET /heavy", 600, 900),
        _st("a", "GET /light", 600, 10),
        _st("b", "GET /rare", 5, 5000),  # poco tráfico: solo entra si tiene hallazgo
        _st("c", "GET /mid", 100, 300),
    ]
    picked = pick_endpoints(stats, {("b", "GET /rare")}, top=2)
    assert [(s.service, s.endpoint) for s in picked] == [("a", "GET /heavy"), ("c", "GET /mid"), ("b", "GET /rare")]


def test_slow_query_escapes_and_uses_the_threshold() -> None:
    q = slow_query("svc", 'GET /x"y', 250.7)
    assert q == '{resource.service.name="svc" && name="GET /x\\"y" && kind=server && duration > 250ms}'


class _FakeTempo:
    def __init__(self, ids: list[str], traces: dict[str, dict[str, Any]]) -> None:
        self.ids, self.traces, self.searches = ids, traces, []

    def search(self, query: str, start: float, end: float, limit: int) -> list[str]:
        self.searches.append(end - start)
        return self.ids

    def trace(self, trace_id: str) -> dict[str, Any]:
        return self.traces[trace_id]


def _otlp(service: str, name: str, ms: float) -> dict[str, Any]:
    span = {
        "spanId": "qqqqqqqqqqo=",
        "name": name,
        "kind": "SPAN_KIND_SERVER",
        "startTimeUnixNano": "0",
        "endTimeUnixNano": str(int(ms * 1e6)),
    }
    res = {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]}
    return {"trace": {"resourceSpans": [{"resource": res, "scopeSpans": [{"spans": [span]}]}]}}


def test_job_widens_the_window_when_the_recent_one_has_few_traces_and_saves() -> None:
    store = AnatomyStore(":memory:")
    tempo = _FakeTempo(["t1"], {"t1": _otlp("a", "GET /heavy", 1200)})
    job = AnatomyJob(store, tempo, sample=8, now=lambda: NOW)
    summary = job.endpoint(_st("a", "GET /heavy", 600, 900, base=400))
    assert tempo.searches == [900, 3600]  # 15 min no alcanzó, se buscó en la hora
    assert summary is not None and summary["threshold_ms"] == 400 and summary["trace_ids"] == ["t1"]
    assert store.latest("a", "GET /heavy")["self_share_p50_pct"] == 100


def _sample(metric: dict[str, str], value: float) -> dict[str, Any]:
    return {"metric": metric, "value": [NOW, str(value)]}


def test_dependencies_from_the_service_graph() -> None:
    def query(q: str) -> list[dict[str, Any]]:
        if 'client="back-nodeapi"' in q and "_total" in q and "failed" not in q and "offset" not in q:
            return [
                _sample({"server": "ms-auth", "connection_type": ""}, 2.0),
                _sample({"server": "10.0.41.55", "connection_type": "database"}, 0.5),
                _sample({"server": "noise", "connection_type": ""}, 0.0001),
            ]
        if 'client="back-nodeapi"' in q and "failed" in q and "offset" in q:
            return [_sample({"server": "ms-auth"}, 0.01)]
        if 'client="back-nodeapi"' in q and "failed" in q:
            return [_sample({"server": "ms-auth"}, 0.1)]
        if 'client="back-nodeapi"' in q and "_total" in q and "offset" in q:
            return [_sample({"server": "ms-auth", "connection_type": ""}, 1.0)]
        if 'client="back-nodeapi"' in q and "client_seconds" in q and "offset" not in q:
            return [_sample({"server": "ms-auth"}, 0.05)]
        if 'server="back-nodeapi"' in q and "_total" in q and "failed" not in q and "offset" not in q:
            return [_sample({"client": "front-julia", "connection_type": ""}, 1.0)]
        return []

    deps = service_dependencies(query, "back-nodeapi")
    assert [(r["name"], r["type"]) for r in deps["calls"]] == [("ms-auth", "servicio"), ("10.0.41.55", "base")]
    auth = deps["calls"][0]
    assert (auth["per_min"], auth["error_pct"], auth["p95_ms"]) == (120.0, 5.0, 50)
    assert (auth["per_min_yesterday"], auth["error_pct_yesterday"]) == (60.0, 1.0)
    assert deps["called_by"][0]["name"] == "front-julia"


def test_sinks_group_the_hidden_bottlenecks_across_endpoints() -> None:
    anatomy = AnatomyStore(":memory:")
    sink = {"target": "msprod:3029", "type": "externo", "traces": 7, "share_p50_pct": 92}
    for ep in ("GET /a", "GET /b"):
        anatomy.save({"service": "nodeapi", "endpoint": ep, "at": NOW, "traces": 8, "ms_p50": 3000, "sink": sink})
    anatomy.save(
        {
            "service": "x",
            "endpoint": "GET /c",
            "at": NOW,
            "traces": 8,
            "ms_p50": 900,
            "sink": {"target": "ms-auth", "type": "servicio", "traces": 8, "share_p50_pct": 80},
        }
    )
    svc = BriefService(Store(":memory:"), anatomy, lambda q: [], lambda *a: [], lambda: [], now=lambda: NOW)
    rows = svc.sinks()["sinks"]
    assert [(r["target"], len(r["endpoints"])) for r in rows] == [("msprod:3029", 2)]  # ms-auth tiene trazas


def test_sink_groups_numbered_nodes_and_drops_rare_ones() -> None:
    from trace_lens.brief import sink_group

    assert sink_group("node-5.internal-utn.org:8108") == "node-*.internal-utn.org:8108"
    assert sink_group("msprod.internal-utn.org:3029") == "msprod.internal-utn.org:3029"
    anatomy = AnatomyStore(":memory:")
    rare = {"target": "x:1", "type": "externo", "traces": 1, "share_p50_pct": 70}
    anatomy.save({"service": "s", "endpoint": "GET /r", "at": NOW, "traces": 8, "ms_p50": 1, "sink": rare})
    svc = BriefService(Store(":memory:"), anatomy, lambda q: [], lambda *a: [], lambda: [], now=lambda: NOW)
    assert svc.sinks()["sinks"] == []


def test_database_ips_get_their_instance_name() -> None:
    def query(q: str) -> list[dict[str, Any]]:
        if 'client="ms-payments"' in q and "_total" in q and "failed" not in q and "offset" not in q:
            return [_sample({"server": "10.0.4.200:27017", "connection_type": "database"}, 1.0)]
        return []

    svc = BriefService(
        Store(":memory:"),
        AnatomyStore(":memory:"),
        query,
        lambda *a: [],
        lambda: [],
        now=lambda: NOW,
        name_of=lambda ip: {"10.0.4.200": "mongo-payments"}.get(ip),
    )
    assert svc.dependencies("ms-payments")["calls"][0]["instance"] == "mongo-payments"


def test_compare_anatomy_with_yesterday() -> None:
    now = {"deps": [{"target": "msprod:3029", "share_p50_pct": 92}]}
    assert "pesaba el 40 %" in compare_anatomy(now, {"deps": [{"target": "msprod:3029", "share_p50_pct": 40}]})
    assert "no aparecía" in compare_anatomy(now, {"deps": []})
    assert compare_anatomy(now, None) == ""


def test_brief_keeps_going_when_a_source_fails_and_flags_non_changes() -> None:
    anatomy = AnatomyStore(":memory:")
    anatomy.save({"service": "a", "endpoint": "GET /heavy", "at": NOW - 60, "deps": [], "text": "En 8 trazas…"})

    def deploys(service: str, start: float, end: float) -> list[Deploy]:
        return [
            Deploy(at=NOW - 3600, source="ecs", service=service, detail="a:9", kind="config", reason="API"),
            Deploy(at=NOW - 600, source="ecs", service=service, detail="a:10", kind="same_code"),
        ]

    def broken(q: str) -> list[dict[str, Any]]:
        raise OSError("prometheus caído")

    svc = BriefService(
        Store(":memory:"), anatomy, broken, deploys, lambda: [_st("a", "GET /heavy", 600, 900, 400)], now=lambda: NOW
    )
    b = svc.brief("a")
    assert b["endpoints"][0]["anatomy"] == "En 8 trazas…" and b["endpoints"][0]["per_min"] == 60.0
    assert "error" in b["dependencies"]
    assert [(c["what"], c["changes_something"]) for c in b["changes_24h"]] == [
        ("un cambio de configuración", True),
        ("un deploy sin cambios (escalado o reinicio)", False),
    ]
