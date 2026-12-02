"""La guía de lectura viaja con la cadena: cada dato trae su explicación, y solo la de los datos que vienen.
Así un dato nuevo de trace-lens no obliga a cambiar el prompt del panel."""

from __future__ import annotations

from trace_lens.guide import guide_for


def _ids(chain) -> set[str]:
    return {g["about"] for g in guide_for(chain)}


def test_siempre_explica_spans_y_senales() -> None:
    assert {"server", "signals"} <= _ids({"found": True, "calls": [], "steps": []})


def test_solo_lo_que_viene() -> None:
    chain = {
        "found": True,
        "calls": [{"reached": False}],
        "origin_calls": [{"callee": "10.0.41.55", "callee_entity": {"name": "mongo"}, "db": {"system": "mongodb"}}],
        "call_routes": [{"routes": []}],
        "patterns": [{"calls": 10}, {"client_calls": 40}],
        "signals": [{"kind": "puntual", "text": "..."}],
    }
    got = _ids(chain)
    assert {"reached", "origin_calls", "call_routes", "callee_entity", "patterns_reached", "patterns_unreached"} <= got
    assert "pocos_no_es_corte" in got
    assert not ({"origin_calls", "call_routes", "callee_entity"} & _ids({"found": True, "calls": [], "steps": []}))


def test_sin_cadena_no_hay_guia() -> None:
    assert guide_for({"found": False}) == []


def test_efecto_historial_y_credencial() -> None:
    chain = {
        "found": True,
        "steps": [{"status_code": 200}],
        "calls": [{"status_code": 401}],
        "call_history": {"failed": 3, "ok": 0},
    }
    assert {"efecto", "historial", "credencial"} <= _ids(chain)
    assert "efecto" not in _ids({"found": True, "steps": [{"status_code": 502}], "calls": []})
