"""Falla esperable: los modelos convierten lo normal en un bug. trace-lens reconoce tres casos con la cadena
(sesión del usuario vencida, regla de negocio, falta un recurso) y separa el 4xx por forma del pedido, que sí
es un bug del que llama. Casos tomados de trazas reales (evals/ai/cases.json)."""

from __future__ import annotations

from trace_lens.expected import expected_signals
from trace_lens.faults import FaultStore, marked_signal, risk_of
from trace_lens.guide import guide_for


def _call(caller, callee, method, target, code, reached=True):
    return {
        "caller": caller,
        "callee": callee,
        "method": method,
        "target": target,
        "status_code": code,
        "reached": reached,
        "error": code >= 400,
    }


def _step(service, code, message="", kind="server"):
    return {
        "service": service,
        "kind": kind,
        "status_code": code,
        "message": message,
        "exceptions": [{"message": message}] if message else [],
    }


def _chain(calls, steps, failed=None, ok=None, caller=None, callee=None):
    ch = {"found": True, "calls": calls, "origin_calls": [], "steps": steps, "signals": []}
    if failed is not None:
        ch["call_history"] = {"caller": caller, "callee": callee, "failed": failed, "ok": ok, "window_min": 30}
    return ch


def _kinds(ch):
    return [(s["kind"], s.get("rule")) for s in expected_signals(ch)]


def test_sesion_del_usuario_vencida_es_esperable() -> None:
    # front-julia → back-nodeapi POST /public-api/session 401, anda la mayoría de las veces.
    ch = _chain(
        [_call("front-julia", "back-nodeapi", "POST", "/public-api/session", 401)],
        [_step("front-julia", 404), _step("front-julia", 401, kind="client")],
        failed=61,
        ok=71,
        caller="front-julia",
        callee="back-nodeapi",
    )
    sig = expected_signals(ch)
    assert _kinds(ch) == [("esperable", "sesion_usuario")]
    assert "quien usa el sistema" in sig[0]["text"] and "71" in sig[0]["text"]


def test_credencial_del_servicio_que_falla_siempre_no_es_esperable() -> None:
    # ms-events → orq-sofia PUT 401 todas las veces: es el appToken del servicio, un bug.
    ch = _chain(
        [_call("ms-events", "orq-sofia", "PUT", "/api/participation-read/update-relation", 401, reached=False)],
        [_step("ms-events", 401)],
        failed=39,
        ok=0,
        caller="ms-events",
        callee="orq-sofia",
    )
    assert _kinds(ch) == []
    # Y un 401 intermitente en una ruta que no es de sesión tampoco: no hay cómo saber de quién es la credencial.
    ch2 = _chain(
        [_call("ms-partner", "ms-back-partners", "GET", "/api/participation", 401)],
        [_step("ms-partner", 200)],
        failed=3,
        ok=20,
        caller="ms-partner",
        callee="ms-back-partners",
    )
    assert _kinds(ch2) == []


def test_sesion_que_termina_en_5xx_avisa_que_el_manejo_es_el_bug() -> None:
    ch = _chain(
        [_call("ms-auth", "sso.example.com", "GET", "/auth/realms/master/protocol/openid-connect/userinfo", 401)],
        [_step("back-nodeapi", 500)],
        failed=5,
        ok=50,
        caller="ms-auth",
        callee="sso.example.com",
    )
    assert "5xx" in expected_signals(ch)[0]["text"]


def test_regla_de_negocio_con_codigo_es_esperable() -> None:
    ch = _chain(
        [_call("back-sofiaorquestador", "ms-payments", "POST", "/api/payment-movements/preview", 422)],
        [
            _step("back-sofiaorquestador", 422),
            _step("ms-payments", 422),
            _step("ms-payments", None, "DESTINATION_DEBT_ALREADY_PAID", kind="internal"),
        ],
        failed=8,
        ok=0,
        caller="back-sofiaorquestador",
        callee="ms-payments",
    )
    sig = expected_signals(ch)
    assert _kinds(ch) == [("esperable", "negocio")]
    assert "DESTINATION_DEBT_ALREADY_PAID" in sig[0]["text"] and "Aparte" not in sig[0]["text"]


def test_regla_de_negocio_nombra_aparte_otras_fallas_de_la_traza() -> None:
    # payments/cart: 422 por la moneda (negocio) y, aparte, 400 de msprod (bug del NaN).
    ch = _chain(
        [
            _call("front-julia", "back-nodeapi", "POST", "/api/payments/cart", 422),
            _call("back-nodeapi", "ms-payments", "POST", "/api/payment/cart", 422),
            _call("back-nodeapi", "msprod", "POST", "/api/dynamic-business-logic/validate-specific-logic", 400, False),
        ],
        [
            _step("front-julia", 200),
            _step("ms-payments", 422),
            _step(
                "ms-payments", None, "The selected payment method currency does not match the debt currency", "internal"
            ),
        ],
    )
    text = expected_signals(ch)[0]["text"]
    assert "currency" in text and "Aparte" in text and "msprod" in text


def test_400_por_forma_del_pedido_es_bug_del_que_llama() -> None:
    ch = _chain(
        [_call("back-nodeapi", "ms-participation", "PUT", "/api/participation/17444085", 400)],
        [_step("back-nodeapi", 200), _step("ms-participation", 400, "request/body must match exactly one schema")],
    )
    assert _kinds(ch) == [("pedido_mal_armado", "forma")]


def test_400_con_frase_sin_codigo_no_se_toma_como_negocio() -> None:
    ch = _chain(
        [_call("a", "b", "POST", "/x", 400)],
        [_step("b", 400, "something went wrong")],
    )
    assert _kinds(ch) == []


def test_falta_un_recurso_de_aws() -> None:
    msg = (
        "An error occurred (ImageNotFoundException) when calling the DescribeImages operation: The image with "
        "imageId {imageDigest:'null', imageTag:'develo'} does not exist"
    )
    ch = _chain(
        [_call("lazy-environments", "api.ecr.us-east-1.amazonaws.com", None, "", 400, False)],
        [_step("lazy-environments", 200), _step("lazy-environments", 400, msg, kind="client")],
    )
    sig = expected_signals(ch)
    assert _kinds(ch) == [("esperable", "artefacto")]
    assert "develo" in sig[0]["text"] and "convención" in sig[0]["text"]


def test_un_5xx_no_es_esperable() -> None:
    ch = _chain(
        [_call("front-owner", "back-owner", "GET", "/api/participation-teacher/totals", 502)],
        [_step("front-owner", 502), _step("back-owner", 502, "Unexpected end of JSON input")],
        failed=2,
        ok=2,
        caller="front-owner",
        callee="back-owner",
    )
    assert _kinds(ch) == []


def test_guia_y_riesgo_con_esperable() -> None:
    ch = _chain(
        [_call("front-julia", "back-nodeapi", "POST", "/public-api/session", 401)],
        [_step("front-julia", 500)],
        failed=40,
        ok=60,
        caller="front-julia",
        callee="back-nodeapi",
    )
    ch["signals"] = expected_signals(ch)
    about = [g["about"] for g in guide_for(ch)]
    assert "esperable" in about and "veredicto" in about
    risk = risk_of(ch)
    assert risk["level"] == "baja" and any("esperable" in r for r in risk["reasons"])


def test_lo_que_marco_una_persona_viaja_como_senal(tmp_path) -> None:
    store = FaultStore(str(tmp_path / "f.db"))
    ch = _chain([_call("a", "b", "GET", "/x", 401)], [_step("a", 401)])
    ch.update({"trace_id": "a" * 32, "at": 1_796_000_000.0, "signature": {"key": "1" * 16, "text": "a → b 401"}})
    store.observe(ch)
    assert marked_signal(store.status("1" * 16)) is None, "abierta sin más: no hay nada que contar"
    store.set_status("1" * 16, "esperable", by="ana", note="token vencido del alumno", at=1_796_000_100.0)
    sig = marked_signal(store.status("1" * 16))
    assert sig["kind"] == "marcada" and "ana" in sig["text"] and "token vencido" in sig["text"]
    store.set_status("1" * 16, "resuelta", by="ana", at=1_796_000_200.0)
    store.observe({**ch, "trace_id": "b" * 32, "at": 1_796_000_300.0})
    assert "volvió a aparecer" in marked_signal(store.status("1" * 16))["text"]
    assert marked_signal(None) is None


def test_la_cadena_trae_lo_marcado(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from trace_lens.api import create_app
    from trace_lens.store import Store

    base = _chain([_call("a", "b", "GET", "/x", 401)], [_step("a", 401)])
    base.update({"at": 1_796_000_000.0, "signature": {"key": "2" * 16, "text": "a → b 401"}, "guide": []})

    class Chainer:
        def chain(self, trace_id, span, code):
            return {**base, "trace_id": trace_id, "signals": []}

    faults = FaultStore(str(tmp_path / "f.db"))
    client = TestClient(create_app(Store(":memory:"), chainer=Chainer(), faults=faults))
    assert client.get(f"/traces/{'a' * 32}/chain").json()["signals"] == []
    faults.set_status("2" * 16, "ruido", by="ana", note="bot de monitoreo")
    got = client.get(f"/traces/{'b' * 32}/chain").json()
    assert [s["kind"] for s in got["signals"]] == ["marcada"]
    assert any(g["about"] == "marcada" for g in got["guide"])
