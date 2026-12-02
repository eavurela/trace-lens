"""Logs de un servicio alrededor de un momento de la traza (lazy-loki): solo errores, avisos y las líneas que
nombran la traza; sin colores, sin datos sensibles, sin repetidos y con tope. El caso real: back-owner
`[customRequest] ... error=Unexpected end of JSON input` que la traza no traía."""

from __future__ import annotations

from trace_lens.trace_logs import TraceLogs, logql

AT = 1_796_228_592.5
TRACE = "445f3009858faac7452b2309386665f1"
NS = 1_000_000_000


class FakeLoki:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def __call__(self, query, start_ns, end_ns, limit):
        self.calls.append((query, start_ns, end_ns, limit))
        return self.rows


ROWS = [
    (int((AT + 0.1) * NS), "\x1b[31merror\x1b[39m [customRequest] entity=x error=Unexpected end of JSON input"),
    (int((AT - 1) * NS), "\x1b[33mwarn\x1b[39m token Bearer abc.def.ghi vencido para ana@example.com"),
    (int((AT + 0.2) * NS), "\x1b[31merror\x1b[39m [customRequest] entity=x error=Unexpected end of JSON input"),
    (int((AT + 0.3) * NS), f"info pedido {TRACE} listo"),
]


def test_filtra_limpia_y_agrupa_repetidos() -> None:
    loki = FakeLoki(ROWS)
    got = TraceLogs(loki, lambda s: s).around("back-owner", AT, trace_id=TRACE)
    assert got["job"] == "back-owner"
    texts = [line["text"] for line in got["lines"]]
    assert texts[0].startswith("warn token Bearer •••"), "orden por hora, sin colores y sin el token"
    assert "ana@example.com" not in " ".join(texts)
    assert texts[1] == "error [customRequest] entity=x error=Unexpected end of JSON input"
    assert got["lines"][1]["count"] == 2, "las líneas iguales van una vez con su cantidad"
    assert got["lines"][2]["trace"] is True, "marca la línea que nombra la traza"
    assert got["total"] == 4


def test_ventana_y_consulta() -> None:
    loki = FakeLoki([])
    TraceLogs(loki, lambda s: s).around("back-owner", AT, before=5, after=10, trace_id=TRACE)
    query, start, end, limit = loki.calls[0]
    assert query == logql("back-owner", "prod", TRACE)
    assert '{job="back-owner", env="prod"}' in query and TRACE in query and "(?i)" in query
    assert (start, end) == (int((AT - 5) * NS), int((AT + 10) * NS))
    assert limit == 200


def test_usa_el_job_de_lazy_para_un_servicio_renombrado() -> None:
    loki = FakeLoki([])
    got = TraceLogs(loki, {"front-juliav2": "front-juliajs"}.get).around("front-juliav2", AT)
    assert got["job"] == "front-juliajs"
    assert '{job="front-juliajs", env="prod"}' in loki.calls[0][0]


def test_tope_de_lineas() -> None:
    rows = [(int((AT + i / 100) * NS), f"error número {i}") for i in range(80)]
    got = TraceLogs(FakeLoki(rows), lambda s: s).around("back-owner", AT, limit=30)
    assert len(got["lines"]) == 30 and got["truncated"] is True


def test_no_pierde_el_error_del_final_de_una_linea_larga() -> None:
    qs = "&".join(f"types-of-learning-proposal={i}" for i in range(40))
    raw = f"error [customRequest] target=http://ms-participation/api/totals?{qs} " + "x" * 600 + " error=Unexpected end"
    got = TraceLogs(FakeLoki([(int(AT * NS), raw)]), lambda s: s).around("back-owner", AT)
    text = got["lines"][0]["text"]
    assert text.endswith("error=Unexpected end") and "totals?…" in text and len(text) <= 400


def test_suma_la_pista_de_los_errores_conocidos() -> None:
    raw = "error [customRequest] target=http://x/api/totals error=Unexpected end of JSON input"
    got = TraceLogs(FakeLoki([(int(AT * NS), raw)]), lambda s: s).around("back-owner", AT)
    assert "sin cuerpo" in got["lines"][0]["hint"]


def test_descarta_lineas_de_acceso_que_anduvieron() -> None:
    rows = [
        (int(AT * NS), "[debug] 200 GET /api/event?status=error message OK"),
        (int(AT * NS) + 1, "[error] 500 GET /api/event message Internal"),
        (int(AT * NS) + 2, f"[debug] 200 GET /api/x?trace={TRACE} message OK"),
    ]
    got = TraceLogs(FakeLoki(rows), lambda s: s).around("ms-events", AT, trace_id=TRACE)
    texts = [line["text"] for line in got["lines"]]
    assert texts == ["[error] 500 GET /api/event message Internal", f"[debug] 200 GET /api/x?trace={TRACE} message OK"]
