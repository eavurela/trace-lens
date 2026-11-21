import pytest

from trace_lens.callers import callers_query, summarize_callers


def _span(service, **attrs):
    attributes = [{"key": "service.name", "value": {"stringValue": service}}]
    attributes += [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]
    return {"spanID": "x", "attributes": attributes}


def test_cuenta_trazas_y_llamadas_por_servicio_que_llama():
    body = {
        "traces": [
            {"spanSet": {"spans": [_span("back-nodeapi"), _span("back-nodeapi")], "matched": 7}},
            {
                "spanSets": [
                    {"spans": [_span("back-nodeapi")], "matched": 1},
                    {"spans": [_span("ms-catalog-sync")], "matched": 2},
                ]
            },
            {"spanSet": {"spans": [_span("ms-catalog-sync")], "matched": 3}},
        ]
    }
    out = summarize_callers(body, limit=200)
    assert out["sampled_traces"] == 3
    assert out["truncated"] is False
    assert out["callers"] == [
        {"service": "back-nodeapi", "traces": 2, "calls": 8},
        {"service": "ms-catalog-sync", "traces": 2, "calls": 5},
    ]


def test_avisa_si_la_muestra_llego_al_limite():
    body = {"traces": [{"spanSet": {"spans": [_span("a")], "matched": 1}}] * 5}
    assert summarize_callers(body, limit=5)["truncated"] is True


def test_la_consulta_busca_la_direccion_en_los_atributos_viejos_y_nuevos():
    q = callers_query("10.0.58.19")
    for attr in ("network.peer.address", "server.address", "net.peer.name", "net.peer.ip"):
        assert f'span.{attr}="10.0.58.19"' in q
    assert q.startswith("{kind=client && (")
    assert q.endswith("| select(resource.service.name)")


@pytest.mark.parametrize("bad", ['10.0.0.1" || true', "a b", "", "x" * 300])
def test_rechaza_direcciones_que_no_son_host_ni_ip(bad):
    with pytest.raises(ValueError):
        callers_query(bad)
