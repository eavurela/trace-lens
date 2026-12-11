import pytest

from trace_lens.baseline import HOUR, Baseline
from trace_lens.detect import EndpointStats
from trace_lens.red import compare_hours, endpoints_red, services_red

WINDOW = 600  # 10 min: calls de la ventana / 10 = por minuto


def ep(
    service,
    endpoint,
    calls,
    errors=0.0,
    p95=100.0,
    base_calls=14400.0,
    base_errors=0.0,
    base_p95=100.0,
    yday=None,
    kind="server",
):
    return EndpointStats(
        service=service,
        endpoint=endpoint,
        calls=calls,
        errors=errors,
        p95_ms=p95,
        base_calls=base_calls,
        base_errors=base_errors,
        base_p95_ms=base_p95,
        calls_yesterday=yday,
        span_kind=kind,
    )


STATS = [
    ep("api", "GET /a", 600, errors=60, p95=900, base_p95=300, yday=500),
    ep("api", "GET /b", 100, p95=50, base_p95=50),
    ep("api", "mongo find", 300, kind="client"),
    ep("web", "GET /", 50, p95=20, base_p95=25),
    ep("idle", "GET /x", 0),
]


def test_servicios_con_su_red_ordenados_por_trafico():
    out = services_red(STATS, WINDOW)
    assert [s["service"] for s in out] == ["api", "web"]
    api = out[0]
    assert api["per_min"] == 70.0
    assert api["error_pct"] == pytest.approx(100 * 60 / 700, abs=0.01)
    assert api["endpoints"] == 2
    # El endpoint más lento y cuánto contra lo habitual.
    assert api["slowest"] == {"endpoint": "GET /a", "p95_ms": 900, "p95_habitual_ms": 300}


def test_endpoints_por_errores_lentitud_o_trafico():
    by_errors = endpoints_red(STATS, "api", "server", "errors", 10, WINDOW)
    assert [e["endpoint"] for e in by_errors] == ["GET /a", "GET /b"]
    a = by_errors[0]
    assert a["per_min"] == 60.0
    assert a["per_min_yesterday"] == 50.0
    assert a["error_pct"] == 10.0
    assert a["error_pct_habitual"] == 0.0
    assert a["p95_ms"] == 900 and a["p95_habitual_ms"] == 300
    assert a["p95_vs_habitual"] == 3.0

    slow = endpoints_red(STATS, "api", "server", "slow", 10, WINDOW)
    assert slow[0]["endpoint"] == "GET /a"
    # Clientes: dependencias del servicio.
    assert [e["endpoint"] for e in endpoints_red(STATS, "api", "client", "traffic", 10, WINDOW)] == ["mongo find"]
    # El tope se respeta.
    assert len(endpoints_red(STATS, "api", "server", "traffic", 1, WINDOW)) == 1


def test_sin_p95_no_rompe():
    stats = [ep("api", "GET /a", 10, p95=None, base_p95=None)]
    row = endpoints_red(stats, "api", "server", "slow", 5, WINDOW)[0]
    assert row["p95_ms"] is None and row["p95_vs_habitual"] is None


NOW = 1_794_500_000.0
TOP = (NOW - 600) // HOUR * HOUR


class FakeProm:
    """Hoy 200 llamadas por hora con 20 errores y lento; ayer 100 con 1 error."""

    def __init__(self):
        from trace_lens.baseline import hour_queries

        self.q = hour_queries()

    def __call__(self, query, time=None):
        today = time > TOP - 12 * HOUR
        key = {"service": "api", "span_name": "GET /a", "span_kind": "SPAN_KIND_SERVER"}

        def s(v, **extra):
            return {"metric": {**key, **extra}, "value": [0, str(v)]}

        calls, errors = (200, 20) if today else (100, 1)
        slow = "1" if today else "0.25"
        table = {
            self.q["calls"]: [s(calls)],
            self.q["errors"]: [s(errors)],
            self.q["http_4xx"]: [],
            self.q["buckets"]: [s(0, le="0.1"), s(calls, le=slow), s(calls, le="+Inf")],
        }
        return table[query]


def test_compara_las_ultimas_horas_contra_ayer_a_la_misma_hora():
    base = Baseline(":memory:", FakeProm(), per_run=48)
    # Además de las 24 h de la base, guarda las de ayer a la misma hora que se pueden comparar.
    base.refresh(NOW, 600)
    out = compare_hours(base, "api", 3, NOW, 600)
    assert out["hours"] == 3
    assert out["hours_available"] == {"today": 3, "yesterday": 3}
    row = out["endpoints"][0]
    assert row["endpoint"] == "GET /a"
    assert row["calls"] == 600 and row["calls_yesterday"] == 300
    assert row["traffic_change_pct"] == 100.0
    assert row["error_pct"] == 10.0 and row["error_pct_yesterday"] == pytest.approx(1.0)
    assert row["p95_ms"] > row["p95_ms_yesterday"]


def test_compara_sin_horas_guardadas_lo_dice():
    base = Baseline(":memory:", FakeProm(), per_run=0)
    out = compare_hours(base, "api", 2, NOW, 600)
    assert out["endpoints"] == []
    assert out["hours_available"] == {"today": 0, "yesterday": 0}


def test_rutas_red_y_compare():
    from fastapi.testclient import TestClient

    from trace_lens.api import create_app
    from trace_lens.red import RedService
    from trace_lens.store import Store

    stats: list = []
    base = Baseline(":memory:", FakeProm(), per_run=0)
    client = TestClient(create_app(Store(":memory:"), red=RedService(lambda: stats, base, WINDOW, now=lambda: NOW)))
    # Sin corrida del detector: 503 con el motivo.
    assert client.get("/red/services").status_code == 503
    stats.extend(STATS)
    body = client.get("/red/services").json()
    assert body["services"][0]["service"] == "api"
    eps = client.get("/red/endpoints", params={"service": "api", "sort": "errors", "limit": 1}).json()
    assert [e["endpoint"] for e in eps["endpoints"]] == ["GET /a"]
    assert client.get("/red/endpoints", params={"service": "a;b"}).status_code == 422
    assert client.get("/red/endpoints", params={"service": "api", "limit": 500}).status_code == 422
    assert client.get("/compare", params={"service": "api", "hours": 7}).status_code == 422
    assert client.get("/compare", params={"service": "api", "hours": 2}).json()["hours"] == 2
