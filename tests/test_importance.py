from trace_lens.detect import EndpointStats, Finding
from trace_lens.importance import Rules, assess, busiest, importance, index_stats, next_streak, stats_key

R = Rules()


def stats(endpoint="GET /x", calls=1000.0, errors=0.0, http_4xx=0.0, service="svc", span_kind="server"):
    return EndpointStats(
        service=service,
        endpoint=endpoint,
        calls=calls,
        errors=errors,
        p95_ms=None,
        base_calls=0,
        base_errors=0,
        base_p95_ms=None,
        calls_yesterday=None,
        span_kind=span_kind,
        http_4xx=http_4xx,
    )


def finding(kind, value, baseline=0.0, endpoint="GET /x", span_kind="server", new=False, codes=()):
    return Finding(
        kind=kind,
        service="svc",
        endpoint=endpoint,
        severity="baja",
        value=value,
        baseline=baseline,
        new=new,
        threshold=0,
        span_kind=span_kind,
        codes=codes,
    )


def test_errores_importan_por_pedidos_fallidos_o_por_porcentaje_con_trafico():
    assert assess(finding("error_rate", 0.03), stats(calls=1000, errors=30), set(), R).candidate
    assert assess(finding("error_rate", 0.06), stats(calls=200, errors=12), set(), R).candidate
    # 25 % pero sobre 40 pedidos (10 fallidos): poco tráfico, menor.
    assert not assess(finding("error_rate", 0.25), stats(calls=40, errors=10), set(), R).candidate
    a = assess(finding("error_rate", 0.03), stats(calls=1000, errors=30), set(), R)
    assert a.affected == 30 and a.reason == "3.0 % de error, 30 pedidos fallidos"


def test_latencia_solo_si_es_grande_lenta_y_de_los_endpoints_con_mas_trafico():
    busy = {stats_key("svc", "GET /x", "server")}
    # El ejemplo del panel: 425 -> 800 ms es menor.
    assert not assess(finding("latency", 800, 425), stats(), busy, R).candidate
    assert assess(finding("latency", 2400, 900), stats(), busy, R).candidate
    # Igual de lenta pero en un endpoint de poco uso.
    assert not assess(finding("latency", 2400, 900), stats(), set(), R).candidate


def test_caida_de_trafico_solo_si_es_casi_total():
    assert assess(finding("traffic_drop", 50, 1000), stats(calls=50), set(), R).candidate
    assert not assess(finding("traffic_drop", 250, 1000), stats(calls=250), set(), R).candidate


def test_4xx_solo_401_403_nuevos_y_masivos():
    f = finding("http_4xx", 0.6, new=True, codes=(("401", 600), ("404", 10)))
    assert assess(f, stats(calls=1000, http_4xx=610), set(), R).reason == "60 % de los pedidos dan 401"
    assert not assess(finding("http_4xx", 0.6, new=True, codes=(("404", 600),)), stats(calls=1000), set(), R).candidate
    assert not assess(finding("http_4xx", 0.6, codes=(("401", 60),)), stats(calls=1000), set(), R).candidate


def test_las_dependencias_nunca_son_importantes_por_si_solas():
    f = finding("error_rate", 0.9, span_kind="client")
    assert not assess(f, stats(calls=5000, errors=4500, span_kind="client"), set(), R).candidate


def test_busiest_toma_los_top_por_servicio():
    s = [stats(f"GET /{i}", calls=i) for i in range(10)] + [stats("GET /otro", 1, service="b")]
    busy = busiest(s, 3)
    assert busy == {stats_key("svc", f"GET /{i}", "server") for i in (9, 8, 7)} | {
        stats_key("b", "GET /otro", "server")
    }
    assert index_stats(s)[stats_key("b", "GET /otro", "server")].calls == 1


def test_importante_recien_despues_de_varias_corridas_seguidas():
    streak = 0
    for _ in range(2):
        streak = next_streak(streak, True)
    assert importance(streak, R) == "menor"
    streak = next_streak(streak, True)
    assert importance(streak, R) == "importante"
    assert next_streak(streak, False) == 0
