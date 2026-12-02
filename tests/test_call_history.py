"""Historial de la llamada que falló: la misma llamada (quién, a qué destino, con qué método) en otras trazas de
la última media hora. Separa "falla siempre" (credencial, configuración, ruta) de "a veces" (dato o momento)."""

from __future__ import annotations

from trace_lens.call_history import call_history, history_query, history_signal, path_regex

AT = 1_796_240_000.0
NS = 1_000_000_000


def _body(starts: list[float], spans_each: int = 1) -> dict:
    return {
        "traces": [
            {
                "traceID": f"{i:032x}",
                "startTimeUnixNano": str(int(s * NS)),
                "spanSets": [{"spans": [{"spanID": f"{i}{j}"} for j in range(spans_each)], "matched": spans_each}],
            }
            for i, s in enumerate(starts)
        ]
    }


CALL = {"caller": "front-felipe-sceu", "callee": "api.ipapi.com", "host": "api.ipapi.com", "method": "GET"}


def test_la_consulta_busca_esa_llamada_por_host_y_metodo() -> None:
    q = history_query(CALL, error=True)
    assert 'resource.service.name="front-felipe-sceu"' in q and "kind=client" in q and "status=error" in q
    assert 'span.server.address="api.ipapi.com"' in q and 'span.http.request.method="GET"' in q
    assert "status!=error" in history_query(CALL, error=False)


def test_filtra_por_la_ruta_con_ids_como_comodin() -> None:
    call = {**CALL, "target": "/api/participation/17444085?x=1"}
    q = history_query(call, error=True)
    assert "/api/participation/[^/?]+" in q, q
    assert "x=1" not in q
    assert path_regex("/") == "" and path_regex("") == ""
    assert path_regex("/api/190.31.219.18") == "/api/[^/?]+", "una IP en la ruta es un dato"


def test_falla_siempre() -> None:
    def search(query, start, end, limit):
        return _body([AT - 1500, AT - 600, AT - 60]) if "status=error" in query else _body([])

    h = call_history(search, CALL, AT)
    assert (h["failed"], h["ok"]) == (3, 0) and h["first_failure_min"] == 25
    text = history_signal(h, CALL)["text"]
    assert "falló las 3 veces" in text and "ninguna anduvo" in text and "no el dato" in text


def test_a_veces_anda() -> None:
    def search(query, start, end, limit):
        return _body([AT - 60]) if "status=error" in query else _body([AT - 900, AT - 300], spans_each=2)

    h = call_history(search, CALL, AT)
    assert (h["failed"], h["ok"]) == (1, 4)
    assert "anduvo 4" in history_signal(h, CALL)["text"]


def test_sin_datos_o_tempo_caido_no_dice_nada() -> None:
    assert history_signal(call_history(lambda *a: _body([]), CALL, AT), CALL) is None

    def boom(*a):
        raise OSError("tempo")

    assert call_history(boom, CALL, AT) is None


def test_sin_http_compara_la_misma_operacion() -> None:
    mongo = {"caller": "ms-payments", "callee": "10.0.4.200", "host": "10.0.4.200", "name": "create $cmd"}
    q = history_query(mongo, error=False)
    assert 'name="create $cmd"' in q and "http" not in q.split("&& (span.server")[0]
    assert '&& name="' not in history_query({**CALL, "name": "GET"}, error=True), "con HTTP alcanza método y ruta"


def test_falla_siempre_dice_algo_distinto_segun_el_codigo() -> None:
    h = {"window_min": 30, "failed": 5, "ok": 0, "first_failure_min": 10}
    assert "credencial" in history_signal(h, {**CALL, "status_code": 401})["text"]
    assert "regla" in history_signal(h, {**CALL, "status_code": 422})["text"]
    assert "verbo" in history_signal(h, {**CALL, "status_code": 405})["text"]
    assert "configuración" in history_signal(h, {**CALL, "status_code": 502})["text"]
