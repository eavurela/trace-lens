import pytest

from trace_lens.entity import TtlCache
from trace_lens.mongo_origin import OriginResolver, ns_callers_query, pick_origin, services_on

AT = 1795660000.0  # 2026-11-26T02:26:40Z


def _task(service: str, first: str = "2026-11-25T00:00:00+00:00", last: str = "2026-11-26T04:00:00+00:00"):
    return {
        "kind": "ecs_task",
        "name": service,
        "attrs": {"service": service},
        "first_seen": first,
        "last_seen": last,
    }


IP_BODY = {
    "recent_holders": [
        {
            "kind": "ec2_instance",
            "name": "prod-ecs-worker",
            "first_seen": "2026-11-19T00:00:00+00:00",
            "last_seen": "2026-11-26T04:00:00+00:00",
        },
        _task("prod-node-exporter"),
        _task("prod-ms-learningproposal"),
        _task("prod-back-admission"),
        # Se fue antes de la consulta: no cuenta.
        _task("prod-ms-participation", last="2026-11-24T10:00:00+00:00"),
    ]
}


def _ecs(name: str) -> str:
    return {"ms-learningproposal": "prod-ms-learningproposal", "back-admission": "prod-back-admission"}.get(
        name, f"prod-{name}"
    )


def test_servicios_en_la_ip_en_ese_momento_sin_infraestructura():
    assert services_on(IP_BODY, AT) == ["prod-ms-learningproposal", "prod-back-admission"]


def test_un_solo_servicio_en_la_instancia_es_ese():
    got = pick_origin(["prod-ms-learningproposal"], [], _ecs)
    assert got["service"] == "ms-learningproposal"
    assert got["how"] == "unico"


def test_varios_se_desempata_con_los_que_llaman_a_la_base():
    both = ["prod-ms-learningproposal", "prod-back-admission"]
    got = pick_origin(both, ["ms-learningproposal", "back-nodeapi"], _ecs)
    assert got["service"] == "ms-learningproposal"
    assert got["how"] == "instancia_y_trazas"


def test_si_siguen_quedando_varios_no_elige():
    both = ["prod-ms-learningproposal", "prod-back-admission"]
    got = pick_origin(both, ["ms-learningproposal", "back-admission"], _ecs)
    assert got["service"] is None
    assert got["candidates"] == ["ms-learningproposal", "back-admission"]


def test_la_coleccion_se_valida_y_tambien_se_busca_por_nombre_del_span():
    q = ns_callers_query("participation_db.participations")
    assert 'span.db.namespace="participation_db"' in q
    assert 'name=~"[A-Za-z]+ participations"' in q
    with pytest.raises(ValueError):
        ns_callers_query('x" || true.y')


def test_la_ip_de_la_vpn_es_la_vpn():
    resolver = OriginResolver(lambda ip: IP_BODY, _Tempo(), _ecs, TtlCache(ttl=300), frozenset({"10.0.11.95"}))
    assert resolver.origin("10.0.11.95", "lp_db.lps", AT)["how"] == "vpn"


def test_si_tempo_falla_quedan_los_candidatos_de_la_instancia():
    class _Broken:
        def search_body(self, query, start, end, limit):
            raise OSError("500")

    got = OriginResolver(lambda ip: IP_BODY, _Broken(), _ecs, TtlCache(ttl=300)).origin("10.0.60.121", "lp_db.lps", AT)
    assert got["service"] is None
    assert got["candidates"] == ["ms-learningproposal", "back-admission"]


class _Tempo:
    def __init__(self) -> None:
        self.calls = 0

    def search_body(self, query, start, end, limit):
        self.calls += 1
        span = {"attributes": [{"key": "service.name", "value": {"stringValue": "ms-learningproposal"}}]}
        return {"traces": [{"spanSets": [{"spans": [span], "matched": 1}]}]}


def test_resolver_cachea_ip_y_base():
    tempo = _Tempo()
    ip_calls: list[str] = []

    def ip_body(ip: str):
        ip_calls.append(ip)
        return IP_BODY

    resolver = OriginResolver(ip_body, tempo, _ecs, TtlCache(ttl=300))
    first = resolver.origin("10.0.60.121", "learning_proposal_db.lps", AT)
    resolver.origin("10.0.60.121", "learning_proposal_db.lps", AT + 10)
    assert first["service"] == "ms-learningproposal"
    assert ip_calls == ["10.0.60.121"]
    assert tempo.calls == 1


def test_sin_servicios_ecs_se_nombra_la_instancia_y_127_es_la_misma_maquina():
    vm = {
        "recent_holders": [
            {
                "kind": "ec2_instance",
                "name": "pentaho-reportes",
                "first_seen": "2026-11-19T00:00:00+00:00",
                "last_seen": "2026-11-26T04:00:00+00:00",
            }
        ]
    }
    resolver = OriginResolver(lambda ip: vm, _Tempo(), _ecs, TtlCache(ttl=300))
    got = resolver.origin("10.0.57.132", "lp_db.lps", AT)
    assert (got["how"], got["instance"]) == ("instancia", "pentaho-reportes")
    assert resolver.origin("127.0.0.1", "lp_db.lps", AT)["how"] == "local"


def test_por_la_vpn_dice_quien_era_con_el_puerto():
    asked = []

    def vpn_user(remote, at):
        asked.append((remote, at))
        return {"cn": "cecilia_acevedo_redtecnologica_org", "vip": "10.8.0.36"}

    vpn = frozenset({"10.0.11.95"})
    resolver = OriginResolver(lambda ip: IP_BODY, _Tempo(), _ecs, TtlCache(ttl=300), vpn, vpn_user)
    got = resolver.origin("10.0.11.95", "lp_db.lps", AT, 48406)
    assert (got["how"], got["user"], got["vpn_ip"]) == ("vpn", "cecilia_acevedo_redtecnologica_org", "10.8.0.36")
    assert asked == [("10.0.11.95:48406", AT)]
    # Sin puerto no hay a quién preguntar: queda como VPN a secas.
    assert "user" not in resolver.origin("10.0.11.95", "lp_db.lps", AT)
