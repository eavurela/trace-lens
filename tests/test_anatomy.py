from __future__ import annotations

import base64

from trace_lens.anatomy import Span, parse_spans, summarize, trace_anatomy


def _s(
    sid: str,
    parent: str | None,
    service: str,
    name: str,
    kind: str,
    start: float,
    end: float,
    attrs: dict[str, str] | None = None,
    error: bool = False,
    message: str = "",
) -> Span:
    return Span(sid, parent, service, name, kind, start, end, attrs or {}, error, message)


MSPROD = {"url.full": "http://msprod.internal-utn.org:3029/api/admission?personId=1"}
AUTH = {"url.full": "http://ms-auth.prod.internal-utn.org/api/portal"}
MONGO = {"db.system": "mongodb", "db.name": "auth", "db.mongodb.collection": "person", "server.address": "10.0.1.5"}


def _admission(total: float = 3470, msprod: float = 3420) -> list[Span]:
    """front-julia → back-nodeapi; back-nodeapi llama a msprod (sin trazas) y a ms-auth (con trazas)."""
    return [
        _s("a", None, "back-nodeapi", "POST /api/ui-comp/:entity", "server", 0, total),
        _s("b", "a", "back-nodeapi", "GET", "client", 10, 10 + msprod, MSPROD),
        _s("c", "a", "back-nodeapi", "GET", "client", 5, 19, AUTH),
        _s("d", "c", "ms-auth", "GET /api/portal", "server", 6, 18),
        _s("e", "d", "ms-auth", "person.find", "client", 7, 9, MONGO),
    ]


def test_one_trace_splits_time_by_what_the_service_calls() -> None:
    a = trace_anatomy(_admission(), "back-nodeapi", "POST /api/ui-comp/:entity")
    assert a is not None
    deps = {d["target"]: d for d in a["deps"]}
    assert deps["msprod.internal-utn.org:3029"]["type"] == "externo"
    assert deps["msprod.internal-utn.org:3029"]["ms"] == 3420
    assert deps["ms-auth"]["type"] == "servicio" and deps["ms-auth"]["calls"] == 1
    assert a["sink"] == {"target": "msprod.internal-utn.org:3029", "type": "externo", "ms": 3420, "share": 0.99}
    # Lo que no está en ninguna llamada: msprod [10, 3430] y ms-auth [5, 19] se pisan → 3425 ms ocupados.
    assert a["self_ms"] == 3470 - 3425


def test_parallel_calls_to_the_same_target_are_not_counted_twice() -> None:
    spans = [
        _s("a", None, "svc", "GET /x", "server", 0, 100),
        _s("b", "a", "svc", "find", "client", 0, 60, MONGO),
        _s("c", "a", "svc", "find", "client", 20, 80, MONGO),
    ]
    a = trace_anatomy(spans, "svc", "GET /x")
    assert a is not None
    assert a["deps"][0]["ms"] == 80 and a["deps"][0]["calls"] == 2
    assert a["deps"][0]["target"] == "mongodb auth.person"


def test_summary_of_the_sample_with_the_main_sink_and_errors() -> None:
    traces = [trace_anatomy(_admission(3470, 3420), "back-nodeapi", "POST /api/ui-comp/:entity")]
    traces.append(trace_anatomy(_admission(2600, 2550), "back-nodeapi", "POST /api/ui-comp/:entity"))
    failing = _admission(1200, 1150)
    failing[1] = _s("b", "a", "back-nodeapi", "GET", "client", 10, 1160, MSPROD, True, "socket hang up")
    traces.append(trace_anatomy(failing, "back-nodeapi", "POST /api/ui-comp/:entity"))
    s = summarize("back-nodeapi", "POST /api/ui-comp/:entity", [t for t in traces if t], 900.0, at=1000.0)
    assert s["traces"] == 3 and s["threshold_ms"] == 900
    assert s["deps"][0]["target"] == "msprod.internal-utn.org:3029"
    assert s["deps"][0]["share_p50_pct"] == 98
    assert s["sink"]["target"] == "msprod.internal-utn.org:3029" and s["sink"]["traces"] == 3
    assert s["errors"] == [{"origin": "back-nodeapi · GET: socket hang up", "traces": 1}]
    assert "msprod.internal-utn.org:3029" in s["text"] and "la traza no sigue" in s["text"]


def test_no_endpoint_span_no_anatomy() -> None:
    assert trace_anatomy(_admission(), "back-nodeapi", "GET /otro") is None


def _b64(hex_id: str) -> str:
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def test_parse_spans_from_tempo_otlp() -> None:
    body = {
        "trace": {
            "resourceSpans": [
                {
                    "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "svc"}}]},
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "spanId": _b64("aa" * 8),
                                    "parentSpanId": _b64("bb" * 8),
                                    "name": "GET",
                                    "kind": "SPAN_KIND_CLIENT",
                                    "startTimeUnixNano": "2000000000",
                                    "endTimeUnixNano": "2500000000",
                                    "attributes": [
                                        {"key": "server.port", "value": {"intValue": "3029"}},
                                        {"key": "url.full", "value": {"stringValue": "http://h/x"}},
                                    ],
                                    "status": {"code": "STATUS_CODE_ERROR", "message": "boom"},
                                }
                            ]
                        }
                    ],
                }
            ]
        }
    }
    (span,) = parse_spans(body)
    assert (span.span_id, span.parent_id, span.kind) == ("aa" * 8, "bb" * 8, "client")
    assert (span.start_ms, span.end_ms) == (2000.0, 2500.0)
    assert span.attrs["server.port"] == "3029" and span.error and span.message == "boom"


def test_the_slowest_occurrence_of_the_endpoint_is_the_one_analysed() -> None:
    spans = [
        _s("x", None, "front", "GET /page", "server", 0, 2000),
        _s("a", "x", "back", "POST /ui/:e", "server", 10, 40),  # rápida
        _s("b", "x", "back", "POST /ui/:e", "server", 50, 1950),  # la que superó el umbral
        _s("c", "b", "back", "GET", "client", 60, 1900, MSPROD),
    ]
    a = trace_anatomy(spans, "back", "POST /ui/:e")
    assert a is not None and a["ms"] == 1900 and a["deps"][0]["ms"] == 1840
