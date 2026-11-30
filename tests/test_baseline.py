import pytest

from trace_lens.baseline import HOUR, Baseline, hour_queries, quantile
from trace_lens.config import Settings
from trace_lens.engine import Engine, collect_stats, stats_queries
from trace_lens.store import Store

KEY = {"service": "svc-a", "span_name": "GET /x", "span_kind": "SPAN_KIND_SERVER"}
NOW = 1_794_500_000.0  # 10:13:20 UTC
TOP = (NOW - 600) // HOUR * HOUR  # última hora completa antes de la ventana actual


def s(value, **labels):
    return {"metric": {**KEY, **labels}, "value": [0, str(value)]}


class HourProm:
    """Cada hora: 100 llamadas, 1 error, 2 4xx; latencias entre 0,1 y 0,5 s."""

    def __init__(self, fail_at: float | None = None):
        self.q = hour_queries()
        self.calls: list[tuple[str, float]] = []
        self.fail_at = fail_at

    def __call__(self, query, time=None):
        self.calls.append((query, time))
        if time == self.fail_at:
            raise TimeoutError("timed out")
        table = {
            self.q["calls"]: [s(100)],
            self.q["errors"]: [s(1)],
            self.q["http_4xx"]: [s(2)],
            self.q["buckets"]: [s(0, le="0.1"), s(50, le="0.25"), s(100, le="0.5"), s(100, le="+Inf")],
        }
        return table[query]


def test_quantile_como_prometheus():
    buckets = {"0.1": 0, "0.25": 50, "0.5": 100, "+Inf": 100}
    # rank 95 cae en (0.25, 0.5]: 0.25 + 0.25 * 45/50
    assert quantile(0.95, buckets) == pytest.approx(0.475)
    assert quantile(0.5, buckets) == pytest.approx(0.25)
    assert quantile(0.95, {"0.1": 0, "+Inf": 0}) is None
    # Si cae en +Inf se devuelve el último límite finito.
    assert quantile(0.95, {"0.1": 10, "+Inf": 100}) == pytest.approx(0.1)


def test_cada_corrida_calcula_pocas_horas_de_la_mas_nueva_hacia_atras():
    prom = HourProm()
    base = Baseline(":memory:", prom, per_run=3)
    assert base.refresh(NOW, 600) == 3
    times = sorted({t for _, t in prom.calls}, reverse=True)
    assert times == [TOP, TOP - HOUR, TOP - 2 * HOUR]
    assert base.hours(NOW, 600) == 3
    # Las horas ya calculadas no se vuelven a pedir.
    prom.calls.clear()
    base.refresh(NOW, 600)
    assert {t for _, t in prom.calls} == {TOP - 3 * HOUR, TOP - 4 * HOUR, TOP - 5 * HOUR}


def test_la_base_suma_las_horas_y_saca_el_p95_de_los_buckets():
    base = Baseline(":memory:", HourProm(), per_run=24)
    base.refresh(NOW, 600)
    results = base.results(NOW, 600)
    assert results["base_calls"] == [s(2400.0)]
    assert results["base_errors"] == [s(24.0)]
    assert results["base_http_4xx"] == [s(48.0)]
    assert float(results["base_p95"][0]["value"][1]) == pytest.approx(0.475)


def test_una_hora_que_falla_no_tumba_la_corrida():
    prom = HourProm(fail_at=TOP - HOUR)
    base = Baseline(":memory:", prom, per_run=3)
    assert base.refresh(NOW, 600) == 1
    assert base.hours(NOW, 600) == 1


def test_el_engine_no_pide_la_base_a_prometheus_si_esta_calculada():
    live = stats_queries(600)
    asked: list[str] = []

    def prom_query(query, time=None):
        asked.append(query)
        if time is not None:
            return HourProm()(query, time)
        return {live["calls"]: [s(200)], live["p95"]: [s(0.1)], live["calls_yesterday"]: [s(200)]}.get(query, [])

    class Prom:
        query = staticmethod(prom_query)

        def query_range(self, *a):
            return []

    store = Store(":memory:")
    base = Baseline(":memory:", prom_query, per_run=24)
    settings = Settings(prometheus_url="p", tempo_url="t")
    engine = Engine(store, Prom(), None, lambda *a: [], settings, now=lambda: NOW, baseline=base)
    engine.run_once()
    assert not [q for q in asked if "[24h]" in q]
    st = engine.last_stats[0]
    assert st.base_calls == 2400 and st.base_p95_ms == pytest.approx(475)


def test_collect_stats_acepta_la_base_calculada():
    base = Baseline(":memory:", HourProm(), per_run=1)
    base.refresh(NOW, 600)
    results = {"calls": [s(10)], "errors": [], "p95": [], "calls_yesterday": [], **base.results(NOW, 600)}
    assert collect_stats(results)[0].base_calls == 100
