import pytest

from trace_lens.entity import TtlCache
from trace_lens.mongo_slow import (
    attach_traces,
    compact_event,
    match_spans,
    parse_overrides,
    source_resolver,
    trace_candidates,
    trace_query,
)

SOURCES = [
    {
        "id": "participation_db",
        "name": "Mongo Participation",
        "labels": {"job": "mongodb", "host": "mongo_participation"},
    },
    {"id": "auth_db", "name": "Mongo Auth", "labels": {"job": "mongodb", "host": "mongo_auth"}},
    {"id": "payments_db", "name": "Mongo Payments", "labels": {"job": "mongodb", "host": "mongo_payments"}},
    {"id": "mongo_stage", "name": "Mongo Stage", "labels": {"job": "mongodb", "host": "mongo-stage"}},
]

EVENT = {
    "timestamp": "2026-11-24T14:29:30.172000+00:00",
    "ns": "participation_db.participations",
    "durationMillis": 24620,
    "remote": "10.0.55.57:38394",
    "ip": "10.0.55.57",
    "queryHash": "A33D5E73",
    "planSummary": "IXSCAN { _id: 1 }",
    "docsExamined": 4574644,
    "keysExamined": 4574644,
    "nreturned": 24,
    "severity": "critical",
    "severityReasons": ["docsPerReturned>=190610", "duration>10s"],
    "exampleCommand": {
        "find": "participations",
        "filter": {"data.typeOfDebt": {"$in": ["annualEnrollment"]}, "email": "juan@x.com"},
        "skip": 14800,
        "limit": 100,
        "lsid": {"id": "x"},
    },
}
END_MS = 1795530570172.0  # 2026-11-24T14:29:30.172Z


def test_la_fuente_sale_del_host_del_log_o_de_una_excepcion():
    resolve = source_resolver(SOURCES, {"ms-payments": "payments_db"})
    assert resolve("mongo-participation") == "participation_db"
    assert resolve("mongo-auth-prod") == "auth_db"
    assert resolve("mongo-stage") == "mongo_stage"
    assert resolve("ms-payments") == "payments_db"
    assert resolve("mongo-otra") is None
    assert parse_overrides("ms-payments=payments_db, mongo1-rs-prod=replicaset") == {
        "ms-payments": "payments_db",
        "mongo1-rs-prod": "replicaset",
    }


def test_cruza_el_span_con_el_evento_por_coleccion_hora_de_fin_y_duracion():
    spans = [
        {"key": "s1", "ns": "participation_db.participations", "end_ms": END_MS + 2, "duration_ms": 24620.4},
        # Misma hora, otra colección: no es.
        {"key": "s2", "ns": "participation_db.buffer", "end_ms": END_MS, "duration_ms": 24620},
        # Misma colección, duración muy distinta: no es.
        {"key": "s3", "ns": "participation_db.participations", "end_ms": END_MS, "duration_ms": 300},
    ]
    found = match_spans(spans, [EVENT])
    assert set(found) == {"s1"}
    assert found["s1"]["durationMs"] == 24620


def test_el_evento_compacto_tapa_los_valores_de_la_consulta():
    out = compact_event(EVENT)
    assert out["shape"] == {
        "find": "participations",
        "filter": {"data.typeOfDebt": {"$in": ["?"]}, "email": "?"},
        "skip": "?",
        "limit": "?",
    }
    assert "juan@x.com" not in str(out)
    assert (out["docsExamined"], out["nreturned"], out["plan"]) == (4574644, 24, "IXSCAN { _id: 1 }")
    assert out["severity"] == "critical"


def test_la_consulta_a_tempo_busca_la_coleccion_con_los_dos_nombres_de_atributo():
    q = trace_query("participation_db.participations", 24620)
    assert 'span.db.namespace="participation_db"' in q and 'span.db.name="participation_db"' in q
    assert 'span.db.collection.name="participations"' in q and "duration>=22158ms" in q
    with pytest.raises(ValueError):
        trace_query('x" || true', 100)


def test_de_las_trazas_encontradas_se_queda_con_la_que_termina_a_la_misma_hora():
    body = {
        "traces": [
            {
                "traceID": "43962b82aa1ef0585d3011693badbd99",
                "rootServiceName": "ms-participation",
                "rootTraceName": "GET /api/participation",
                "spanSet": {
                    "spans": [
                        {
                            "startTimeUnixNano": str(int((END_MS + 2 - 24620) * 1e6)),
                            "durationNanos": str(int(24620 * 1e6)),
                            "attributes": [{"key": "service.name", "value": {"stringValue": "ms-participation"}}],
                        }
                    ]
                },
            },
            {
                "traceID": "ffff",
                "rootServiceName": "otro",
                "spanSet": {
                    "spans": [
                        {"startTimeUnixNano": str(int((END_MS - 90000) * 1e6)), "durationNanos": str(int(24620 * 1e6))}
                    ]
                },
            },
        ]
    }
    found = trace_candidates(body, END_MS, 24620)
    assert [c["trace_id"] for c in found] == ["43962b82aa1ef0585d3011693badbd99"]
    assert found[0]["service"] == "ms-participation"


class _FakeTempo:
    """Una búsqueda por colección: devuelve un span que coincide solo con el primer evento."""

    def __init__(self, end_ms, duration_ms):
        self.calls = []
        self._end_ms = end_ms
        self._duration_ms = duration_ms

    def search_body(self, query, start, end, limit):
        self.calls.append(query)
        span = {
            "startTimeUnixNano": str(int((self._end_ms - self._duration_ms) * 1e6)),
            "durationNanos": str(int(self._duration_ms * 1e6)),
            "attributes": [{"key": "service.name", "value": {"stringValue": "ms-participation"}}],
        }
        return {"traces": [{"traceID": "abc", "rootServiceName": "ms-participation", "spanSet": {"spans": [span]}}]}


def test_cada_consulta_lenta_trae_su_traza_si_la_hay_y_queda_en_cache():
    first = compact_event(EVENT)
    second = {**first, "timestamp": "2026-11-24T15:00:00+00:00", "durationMs": 900}
    tempo = _FakeTempo(END_MS, 24620)
    cache = TtlCache(ttl=600)
    out = attach_traces(tempo, [first, second], cache)
    assert len(tempo.calls) == 2
    assert out[0]["trace"]["trace_id"].endswith("abc")
    assert out[0]["trace"]["service"] == "ms-participation"
    # La que no tiene traza no ofrece ninguna.
    assert out[1]["trace"] is None
    # La segunda vez sale del cache, sin volver a buscar.
    attach_traces(tempo, [first, second], cache)
    assert len(tempo.calls) == 2


def test_la_fuente_de_un_hallazgo_sale_del_servidor_mas_llamado():
    from trace_lens.mongo_slow import common_target, source_query

    def span(peer, db):
        return {
            "attributes": [
                {"key": "server.address", "value": {"stringValue": peer}},
                {"key": "db.name", "value": {"stringValue": db}},
            ]
        }

    body = {
        "traces": [
            {"spanSets": [{"spans": [span("10.0.41.55", "participation_db"), span("10.0.41.55", "participation_db")]}]},
            {"spanSets": [{"spans": [span("10.0.9.9", "otra_db")]}]},
        ]
    }
    assert common_target(body) == ("10.0.41.55", "participation_db")
    assert 'name="aggregate $cmd"' in source_query("ms-participation", "aggregate $cmd")
    with pytest.raises(ValueError):
        source_query("ms-participation", 'x" || true')
