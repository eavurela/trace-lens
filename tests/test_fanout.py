import pytest

from trace_lens.fanout import call_shape, fanout_query, summarize_fanout

NODE = "http://node-2.internal-utn.org:8108/collections/lpe_catalog/documents/search"


def _span(ms, url):
    return {
        "durationNanos": str(int(ms * 1e6)),
        "attributes": [{"key": "url.full", "value": {"stringValue": url}}],
    }


def _trace(root_service, root, total_ms, spans, matched=None):
    return {
        "rootServiceName": root_service,
        "rootTraceName": root,
        "durationMs": total_ms,
        "spanSet": {"spans": spans, "matched": matched or len(spans)},
    }


def test_por_endpoint_raiz_cuenta_llamadas_forma_y_peso_en_el_tiempo():
    page = [_span(50, f"{NODE}?q=*&per_page=250"), _span(50, f"{NODE}?q=juan&per_page=0")]
    body = {
        "traces": [
            # Tempo mostró 2 de 6 llamadas: el tiempo se estima con el promedio de las mostradas.
            _trace("front-felipe-sceu", "GET", 1000, page, matched=6),
            _trace("front-felipe-sceu", "GET", 3000, page, matched=6),
            _trace("back-nodeapi", "POST /public-api/search", 200, [_span(20, f"{NODE}?per_page=250")]),
        ]
    }
    out = summarize_fanout(body, limit=300)
    top = out["by_root"][0]
    assert (top["root_service"], top["traces"], top["calls_per_trace"]) == ("front-felipe-sceu", 2, 6.0)
    assert top["dependency_ms_p50"] == 300
    assert top["dependency_share_p50_pct"] == 20
    assert {"target": "lpe_catalog", "per_page": "250", "share_pct": 50} in top["calls"]
    assert "juan" not in str(out)


def test_forma_de_una_llamada_sin_url():
    assert call_shape("") == ("?", "-")
    assert call_shape("http://h/health") == ("/health", "-")


@pytest.mark.parametrize("bad", [[], ['10.0.0.1" || true'], ["10.0.0.1"] * 11])
def test_valida_las_direcciones(bad):
    with pytest.raises(ValueError):
        fanout_query(bad)
