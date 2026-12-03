"""La cadena de una falla: el caso real de ms-learningproposal (POST a back-nodeapi que devuelve 502 del
balanceador, `fetch` que parsea HTML como JSON dentro de un Promise.all), armado a mano sin datos reales."""

import base64

from trace_lens.chain import build_chain, host_service, parse_spans, parse_stack, repo_path, scrub, signals
from trace_lens.chain_service import ChainService, pattern_signals
from trace_lens.explain import Deploy
from trace_lens.store import Store

T0 = 1_796_040_000

STACK = """Error: Unexpected token < in JSON at position 0
    at fetch (file:///home/node/app/src/util/index.js:69:28)
    at process.processTicksAndRejections (node:internal/process/task_queues:95:5)
    at async isSpecificBusinessLogicValid (file:///home/node/app/src/util/index.js:77:22)
    at async Promise.all (index 10)
    at async file:///home/node/app/src/helpers/studentAcademicStatus.js:145:34
    at Object.<anonymous> (/home/node/app/node_modules/express/lib/router.js:10:3)"""


def sid(n: int) -> str:
    return base64.b64encode(bytes.fromhex(f"{n:016x}")).decode()


def span(n, parent, name, kind, *, error=False, msg="", attrs=None, events=None, start=0.0, end=1.0):
    return {
        "spanId": sid(n),
        "parentSpanId": sid(parent) if parent else "",
        "name": name,
        "kind": f"SPAN_KIND_{kind}",
        "status": {"code": "STATUS_CODE_ERROR", "message": msg} if error else {},
        "startTimeUnixNano": str(int((T0 + start) * 1e9)),
        "endTimeUnixNano": str(int((T0 + end) * 1e9)),
        "attributes": [{"key": k, "value": {"stringValue": str(v)}} for k, v in (attrs or {}).items()],
        "events": events or [],
    }


def resource(service, spans):
    return {
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": spans}],
    }


EXC = {
    "name": "exception",
    "attributes": [
        {"key": "exception.type", "value": {"stringValue": "Error"}},
        {"key": "exception.message", "value": {"stringValue": "Unexpected token < in JSON at position 0"}},
        {"key": "exception.stacktrace", "value": {"stringValue": STACK}},
    ],
}

BODY = {
    "trace": {
        "resourceSpans": [
            resource(
                "front-julia",
                [
                    span(1, None, "GET /", "SERVER", attrs={"http.response.status_code": 200}),
                    span(
                        2,
                        1,
                        "GET",
                        "CLIENT",
                        error=True,
                        attrs={
                            "http.request.method": "GET",
                            "http.response.status_code": 502,
                            "url.full": "http://back-nodeapi.prod.internal-utn.org/api/x/1?token=abc&page=2",
                        },
                    ),
                ],
            ),
            resource(
                "back-nodeapi",
                [
                    span(
                        3,
                        2,
                        "GET /api/:entity/:id",
                        "SERVER",
                        error=True,
                        attrs={
                            "http.request.method": "GET",
                            "http.route": "/api/:entity/:id",
                            "http.response.status_code": 502,
                        },
                    ),
                    span(
                        4,
                        3,
                        "GET",
                        "CLIENT",
                        error=True,
                        attrs={
                            "http.request.method": "GET",
                            "http.response.status_code": 502,
                            "server.address": "ms-learningproposal.prod.internal-utn.org",
                            "url.full": "http://ms-learningproposal.prod.internal-utn.org/api/lpe/1/programs",
                        },
                    ),
                ],
            ),
            resource(
                "ms-learningproposal",
                [
                    span(
                        5,
                        4,
                        "GET /api/lpe/:id/programs",
                        "SERVER",
                        error=True,
                        attrs={
                            "http.request.method": "GET",
                            "http.route": "/api/lpe/:id/programs",
                            "http.response.status_code": 502,
                        },
                    ),
                    span(
                        6,
                        5,
                        "request handler - /api/lpe/:id/programs",
                        "INTERNAL",
                        error=True,
                        msg="Unexpected token < in JSON at position 0",
                        events=[EXC],
                    ),
                    span(
                        7,
                        6,
                        "POST",
                        "CLIENT",
                        error=True,
                        attrs={
                            "http.request.method": "POST",
                            "http.response.status_code": 502,
                            "server.address": "back-nodeapi.prod.internal-utn.org",
                            "url.full": "http://back-nodeapi.prod.internal-utn.org/api/business-logic/validateSpecificLogic",
                        },
                        start=0.5,
                        end=0.55,
                    ),
                    span(
                        8,
                        6,
                        "mongodb.find",
                        "CLIENT",
                        attrs={
                            "db.system.name": "mongodb",
                            "db.operation.name": "find",
                            "db.collection.name": "subjects",
                            "db.query.text": '{"email": "ana@example.com"}',
                        },
                    ),
                ],
            ),
        ]
    }
}


def test_stack_solo_codigo_propio_y_promise_all():
    frames, notes = parse_stack(STACK)
    assert [(f.path, f.line, f.function) for f in frames] == [
        ("src/util/index.js", 69, "fetch"),
        ("src/util/index.js", 77, "isSpecificBusinessLogicValid"),
        ("src/helpers/studentAcademicStatus.js", 145, ""),
    ]
    assert notes == ("Promise.all",)
    py, _ = parse_stack('  File "/app/src/api/routes.py", line 12, in handler')
    assert py[0].path == "src/api/routes.py" and py[0].line == 12
    go, _ = parse_stack("\t/app/handler/authentication.go:64 +0x1d")
    assert go[0].path == "handler/authentication.go"
    assert repo_path("node:internal/x") is None and repo_path("/usr/lib/node/x.js") is None


def test_hosts_y_datos_sensibles():
    assert host_service("back-nodeapi.prod.internal-utn.org") == "back-nodeapi"
    assert host_service("10.0.1.2") == "10.0.1.2"
    assert "ana@" not in scrub("usuario ana@example.com") and "•••" in scrub("Bearer abcdefghijklmnop")


def test_camino_desde_el_span_elegido_y_donde_nace():
    ch = build_chain(parse_spans(BODY), f"{7:016x}")
    assert ch["services"] == ["front-julia", "back-nodeapi", "ms-learningproposal"]
    assert [s["span_id"][-1] for s in ch["steps"]] == ["1", "2", "3", "4", "5", "6", "7"]
    assert ch["origin_span"] == f"{6:016x}", "donde explota el código (tiene la excepción)"
    last = ch["calls"][-1]
    assert (last["caller"], last["callee"], last["reached"], last["status_code"]) == (
        "ms-learningproposal",
        "back-nodeapi",
        False,
        502,
    )
    assert ch["calls"][0]["target"] == "/api/x/1?token=•••&page=2"


def test_sin_span_pedido_va_a_donde_nace_el_error():
    ch = build_chain(parse_spans(BODY))
    # Nace en la llamada que falló (sin error debajo); el código explota en su padre, que tiene la excepción.
    assert ch["target_span"] == f"{7:016x}" and ch["origin_span"] == f"{6:016x}"


def test_senales_del_caso():
    kinds = {s["kind"]: s["text"] for s in signals(build_chain(parse_spans(BODY), f"{7:016x}"))}
    assert "nace en la llamada de ms-learningproposal a back-nodeapi" in kinds["propagacion"]
    assert "no se llegó a procesar" in kinds["no_llego"] and "no que falten destinos sanos" in kinds["no_llego"]
    assert "HTML" in kinds["patron"] and "Promise.allSettled" in kinds["promise_all"]
    assert "falla_llamado" not in kinds, "los de arriba solo propagan"


def test_senales_de_patron():
    base = {"caller": "a", "callee": "b", "window": "15m", "callers": []}
    assert pattern_signals({**base, "calls": 200, "failed": 199, "failed_pct": 99.5})[0]["kind"] == "contrato"
    assert pattern_signals({**base, "calls": 200, "failed": 4, "failed_pct": 2.0})[0]["kind"] == "puntual"
    solo = pattern_signals(
        {
            **base,
            "calls": 200,
            "failed_pct": 80.0,
            "callers": [
                {"caller": "a", "calls": 200, "failed_pct": 80.0},
                {"caller": "c", "calls": 500, "failed_pct": 0.1},
            ],
        }
    )
    assert [s["kind"] for s in solo] == ["solo_este_llamador"]
    todos = pattern_signals(
        {**base, "calls": 200, "failed_pct": 80.0, "callers": [{"caller": "c", "calls": 500, "failed_pct": 90.0}]}
    )
    assert [s["kind"] for s in todos] == ["todos_los_llamadores"]
    assert pattern_signals({**base, "calls": 5, "failed_pct": 100.0}) == []


def test_servicio_suma_patron_deploy_y_codigo():
    asked = []

    def prom(query, time=None):
        asked.append(query)
        if "http_status_code" in query:
            return [{"metric": {}, "value": [0, "37"]}]
        return [{"metric": {}, "value": [0, "400"]}]

    def deploys(service, since, until):
        if service == "back-nodeapi":
            return [
                Deploy(at=T0 - 300, source="lazy", service=service, detail="rollout", commit="abc1234def", kind="code")
            ]
        return []

    code_calls = []

    def code(path, params):
        code_calls.append((path, params))
        return {"path": params.get("path"), "lines": ["x"], "commit": {"sha": "f" * 40, "found": True}}

    svc = ChainService(lambda t: BODY, prom, deploys, Store(":memory:"), code)
    ch = svc.chain("ab" * 16, f"{7:016x}")
    kinds = [s["kind"] for s in ch["signals"]]
    assert "no_llego_cuantos" in kinds and "deploy_reciente" in kinds
    assert ch["patterns"][0]["same_code"] == 37 and len(ch["patterns"]) == 1
    assert ch["deploys"]["back-nodeapi"]["minutes_before"] == 5
    frames = [p for w, p in code_calls if w == "source"]
    assert frames[0]["service"] == "ms-learningproposal" and frames[0]["line"] == 69
    assert any(w == "handler" for w, _ in code_calls)
    assert ch["gaps"] == []
    assert {g["about"] for g in ch["guide"]} >= {"server", "signals"}, "la guía viaja con la cadena"
    assert len(ch["signature"]["key"]) == 16, "y la firma de la falla"


def test_si_una_fuente_falla_la_cadena_sale_igual():
    def broken(*a, **k):
        raise OSError("caída")

    ch = ChainService(lambda t: BODY, broken, broken, Store(":memory:"), broken).chain("ab" * 16, None)
    assert ch["found"] and ch["steps"] and any("patrón" in g for g in ch["gaps"])


def test_endpoint_http():
    from fastapi.testclient import TestClient

    from trace_lens.api import create_app

    class Fake:
        def chain(self, trace_id, span_id, with_code):
            return {"found": True, "trace_id": trace_id, "span": span_id, "code": with_code}

    client = TestClient(create_app(Store(":memory:"), chainer=Fake()))
    body = client.get(f"/traces/{'AB' * 16}/chain", params={"span": "00000000000000aa", "code": "false"}).json()
    assert body == {"found": True, "trace_id": "ab" * 16, "span": "00000000000000aa", "code": False}
    assert client.get("/traces/no-hex/chain").status_code == 422
    assert TestClient(create_app(Store(":memory:"))).get(f"/traces/{'a' * 32}/chain").status_code == 503


# El caso de back-owner: devuelve 502, pero todo lo que llamó (ms-auth, ms-participation) respondió 200. El
# error nace en back-owner después de recibir las respuestas; la cadena tiene que mostrar esas llamadas y sus
# servicios, aunque no tengan error.
OWNER = {
    "trace": {
        "resourceSpans": [
            resource(
                "front-owner",
                [
                    span(
                        1, None, "GET /api/:entity/:id", "SERVER", error=True, attrs={"http.response.status_code": 502}
                    ),
                    span(
                        2,
                        1,
                        "GET",
                        "CLIENT",
                        error=True,
                        attrs={
                            "http.request.method": "GET",
                            "http.response.status_code": 502,
                            "url.full": "http://back-owner.prod.internal-utn.org/api/participation-teacher/totals",
                        },
                    ),
                ],
            ),
            resource(
                "back-owner",
                [
                    span(3, 2, "GET /api/:entity/:id", "SERVER", error=True, attrs={"http.response.status_code": 502}),
                    span(4, 3, "request handler - /api/:entity/:id", "INTERNAL"),
                    span(
                        5,
                        4,
                        "POST",
                        "CLIENT",
                        attrs={
                            "http.request.method": "POST",
                            "http.response.status_code": 200,
                            "url.full": "http://ms-auth.prod.internal-utn.org/public-api/user/token",
                        },
                        start=0.1,
                    ),
                    span(
                        7,
                        4,
                        "GET",
                        "CLIENT",
                        attrs={
                            "http.request.method": "GET",
                            "http.response.status_code": 200,
                            "url.full": "http://ms-participation.prod.internal-utn.org/api/participation-teacher/totals?x=1",
                        },
                        start=0.3,
                    ),
                ],
            ),
            resource(
                "ms-auth",
                [span(6, 5, "POST /public-api/user/token", "SERVER", attrs={"http.response.status_code": 200})],
            ),
            resource(
                "ms-participation",
                [
                    span(
                        9,
                        8,
                        "mongodb.aggregate",
                        "CLIENT",
                        attrs={"db.system.name": "mongodb", "net.peer.name": "10.0.41.55"},
                        start=0.32,
                    ),
                    span(
                        8,
                        7,
                        "GET /api/participation-teacher/totals",
                        "SERVER",
                        attrs={"http.response.status_code": 200, "http.route": "/api/participation-teacher/totals"},
                        start=0.31,
                    ),
                ],
            ),
        ]
    }
}


def test_si_el_error_nace_en_un_servidor_muestra_lo_que_llamo_aunque_haya_andado() -> None:
    chain = build_chain(parse_spans(OWNER))
    assert chain["origin_span"] == f"{3:016x}"
    below = chain["origin_calls"]
    assert [(c["callee"], c["status_code"], c["reached"]) for c in below] == [
        ("ms-auth", 200, True),
        ("ms-participation", 200, True),
        ("10.0.41.55", None, False),
    ], "también los saltos siguientes (la base de ms-participation)"
    assert below[1]["callee_endpoint"] == "GET /api/participation-teacher/totals"
    assert chain["services"] == ["front-owner", "back-owner", "ms-auth", "ms-participation"]
    texts = " ".join(s["text"] for s in signals(chain))
    assert "después de recibir" in texts and "ms-participation 200" in texts
    assert "10.0.41.55" not in texts, "la señal habla solo de lo que llamó back-owner"


def test_sin_llamadas_debajo_no_agrega_nada() -> None:
    chain = build_chain(parse_spans(BODY))
    assert chain["origin_calls"] == []


# El caso de ms-partner: en una traza enorme, GET /api/participation a ms-back-partners falla siempre (401) y las
# llamadas al mismo servicio por /public-api/ui-comp/... andan. Falla esa ruta, no la credencial en general.
def _partner(extra_same_route_ok: int = 0):
    calls = []
    n = 10
    for i in range(3):
        n += 1
        calls.append(
            span(
                n,
                1,
                "GET",
                "CLIENT",
                error=True,
                start=0.1 + i / 100,
                attrs={
                    "http.request.method": "GET",
                    "http.response.status_code": 401,
                    "url.full": f"http://ms-back-partners.prod.internal-utn.org/api/participation?skip={i}",
                },
            )
        )
    for i in range(5 + extra_same_route_ok):
        n += 1
        path = "/api/participation" if i >= 5 else f"/public-api/ui-comp/participation/{1000 + i}"
        calls.append(
            span(
                n,
                1,
                "GET",
                "CLIENT",
                start=0.2 + i / 100,
                attrs={
                    "http.request.method": "GET",
                    "http.response.status_code": 200,
                    "url.full": f"http://ms-back-partners.prod.internal-utn.org{path}?a=1",
                },
            )
        )
    return {
        "trace": {
            "resourceSpans": [
                resource(
                    "ms-partner",
                    [
                        span(
                            1,
                            None,
                            "POST /public-api/partner/events",
                            "SERVER",
                            attrs={"http.response.status_code": 200},
                        )
                    ]
                    + calls,
                ),
                # Las que llegan las atiende un servicio que en las trazas se llama distinto que su host.
                resource("back-partners", [span(90, 14, "GET /public-api/ui-comp/participation/:id", "SERVER")]),
            ]
        }
    }


def test_rutas_al_mismo_destino_separa_ruta_rota_de_credencial() -> None:
    chain = build_chain(parse_spans(_partner()))
    routes = chain["call_routes"][0]
    # El host es ms-back-partners.prod…, pero las llamadas que llegan las atiende back-partners: la cadena usa
    # ese nombre (el de la traza y el del código), también en las que no llegaron.
    assert (routes["caller"], routes["callee"]) == ("ms-partner", "back-partners")
    assert routes["service"] == "back-partners"
    failing = [c for c in chain["calls"] + chain["origin_calls"] if c.get("status_code") == 401]
    assert failing and all(c["callee"] == "back-partners" for c in failing)
    assert "back-partners" in chain["services"], "el destino entra al alcance con su nombre de las trazas"
    by = {(r["method"], r["path"]): r["codes"] for r in routes["routes"]}
    assert by[("GET", "/api/participation")] == {"401": 3}
    assert by[("GET", "/public-api/ui-comp/participation/{id}")] == {"200": 5}, "los ids van como {id}"
    texts = " ".join(s["text"] for s in signals(chain))
    assert "falló las 3 veces" in texts and "las otras rutas" in texts


def test_misma_ruta_que_a_veces_anda_es_dato_o_momento() -> None:
    chain = build_chain(parse_spans(_partner(extra_same_route_ok=4)))
    texts = " ".join(s["text"] for s in signals(chain))
    assert "anduvo 4 y falló 3" in texts


def test_lo_que_no_es_servicio_se_describe_y_trae_la_consulta() -> None:
    """10.0.41.55 en la traza es mongo-participation: la cadena lo dice (y la consulta), no una IP suelta."""
    seen = []

    def describe(address, at):
        seen.append((address, at))
        # Como describe_entity: la entidad sola.
        return {
            "name": "mongo-participation",
            "kind": "mongodb",
            "status": "ok",
            "checks": [{"text": "125 conexiones"}, {"text": "CPU 4 %"}],
            "host": {"cpu_pct": 4.0},
        }

    svc = ChainService(lambda t: OWNER, lambda q, time=None: [], lambda *a: [], Store(":memory:"), None, describe)
    ch = svc.chain("cd" * 16)
    mongo = next(c for c in ch["origin_calls"] if c["callee"] == "10.0.41.55")
    assert mongo["db"]["system"] == "mongodb"
    assert mongo["callee_entity"] == {
        "name": "mongo-participation",
        "kind": "mongodb",
        "status": "ok",
        "checks": ["125 conexiones", "CPU 4 %"],
    }
    assert [a for a, _ in seen] == ["10.0.41.55"], "solo lo que no es un servicio de la traza, una vez"


def test_pista_de_validacion_openapi() -> None:
    from trace_lens.chain import KNOWN_ERRORS

    msg = "request/body must NOT be valid, request/body must match exactly one schema in oneOf"
    hints = [h for pattern, h in KNOWN_ERRORS if pattern.search(msg)]
    assert len(hints) == 1 and "src/openapi" in hints[0] and "not:" in hints[0]


def test_quien_llamo_cuando_no_esta_trazado() -> None:
    body = {
        "trace": {
            "resourceSpans": [
                resource(
                    "ms-participation",
                    [
                        span(
                            1,
                            None,
                            "GET",
                            "SERVER",
                            error=True,
                            attrs={
                                "http.response.status_code": 405,
                                "url.path": "/api/participation/fetch-by-many",
                                "network.peer.address": "::ffff:10.0.37.176",
                                "client.address": "10.0.2.233",
                                "user_agent.original": "node-fetch/1.0",
                            },
                        ),
                    ],
                )
            ]
        }
    }
    asked = []

    def describe(address, at):
        asked.append(address)
        return {"name": "orq-sofia", "kind": "ec2"}

    ch = ChainService(lambda t: body, lambda q, time=None: [], lambda *a: [], Store(":memory:"), None, describe).chain(
        "ef" * 16
    )
    assert ch["steps"][0]["client_address"] == "10.0.2.233"
    assert ch["caller_entity"] == {
        "address": "10.0.2.233",
        "name": "orq-sofia",
        "kind": "ec2",
        "user_agent": "node-fetch/1.0",
    }
    assert asked == ["10.0.2.233"]
    assert "caller_entity" in {g["about"] for g in ch["guide"]}
