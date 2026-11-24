import pytest

from trace_lens.entity import TtlCache, describe_entity, instances_for

PARTICIPATION = {
    "ip": "10.0.41.55",
    "found": True,
    "instances": [
        {
            "id": "i-0523",
            "name": "mongo-participation",
            "instance_type": "t3.xlarge",
            "private_ip": "10.0.41.55",
            "state": "running",
        }
    ],
}
AUTH_DOMAIN = {
    "host": "mongo-auth.internal-utn.org",
    "found": False,
    "dns": ["10.0.45.153"],
    "route53": [
        {
            "name": "mongo-auth.internal-utn.org",
            "target": {
                "kind": "ips",
                "ips": [
                    {"ip": "10.0.45.153", "instance": "mongo-auth-prod", "instance_id": "i-0acc", "state": "running"}
                ],
            },
        }
    ],
}


def _stack(routes):
    def get(path):
        return routes[path]

    return get


def _prom(values, past=None, at=None):
    """PromQL -> resultado; cada clave es un pedazo que tiene que estar en la consulta.
    Con ``past``, las consultas evaluadas en ``at`` devuelven esos valores (lo que pasaba en ese momento)."""

    def query(expr, time=None):
        table = {**values, **(past or {})} if time is not None and time == at else values
        for needle, result in table.items():
            if needle in expr:
                return [{"metric": m, "value": [0, str(v)]} for m, v in result]
        return []

    return query


HEALTHY_MONGO = {
    'up{instance="10.0.41.55:9100"}': [({}, 1)],
    "node_cpu_seconds_total": [({}, 23.4)],
    "node_memory_MemAvailable_bytes": [({}, 61.0)],
    "node_filesystem_avail_bytes": [({"mountpoint": "/"}, 40.2)],
    'mongodb_up{instance="mongo-participation:"}': [({}, 1)],
    "mongodb_ss_connections": [({"conn_type": "current"}, 157), ({"conn_type": "available"}, 51043)],
    "mongodb_ss_opcounters": [({}, 36.7)],
    "mongodb_ss_globalLock_currentQueue": [({}, 0)],
    "mongodb_ss_uptime": [({}, 57228)],
}


def test_una_ip_de_mongo_se_reconoce_con_su_instancia_y_su_estado():
    stack = _stack({"/ip/10.0.41.55": PARTICIPATION})
    out = describe_entity("10.0.41.55", stack, _prom(HEALTHY_MONGO))
    assert (out["known"], out["kind"], out["name"]) == (True, "mongodb", "mongo-participation")
    assert out["instance_type"] == "t3.xlarge"
    assert out["status"] == "ok"
    assert out["mongo"]["connections"] == 157
    assert out["host"]["cpu_pct"] == 23.4
    assert out["monitored"] == {"host": True, "mongo": True}


def test_un_nombre_dns_se_resuelve_por_route53_a_la_instancia():
    found = instances_for("mongo-auth.internal-utn.org", _stack({"/domain/mongo-auth.internal-utn.org": AUTH_DOMAIN}))
    assert found == [{"id": "i-0acc", "name": "mongo-auth-prod", "ip": "10.0.45.153", "type": None, "state": "running"}]


def test_disco_casi_lleno_y_reinicio_reciente_se_marcan():
    values = {
        **HEALTHY_MONGO,
        "node_filesystem_avail_bytes": [({"mountpoint": "/"}, 96.0)],
        "mongodb_ss_uptime": [({}, 600)],
    }
    out = describe_entity("10.0.41.55", _stack({"/ip/10.0.41.55": PARTICIPATION}), _prom(values))
    assert out["status"] == "crit"
    texts = " | ".join(c["text"] for c in out["checks"])
    assert "Disco /" in texts and "96" in texts
    assert "se reinició hace 10 min" in texts


def test_mongo_caido_es_critico():
    values = {**HEALTHY_MONGO, 'mongodb_up{instance="mongo-participation:"}': [({}, 0)]}
    out = describe_entity("10.0.41.55", _stack({"/ip/10.0.41.55": PARTICIPATION}), _prom(values))
    assert out["status"] == "crit"
    assert any(c["what"] == "mongodb" and c["state"] == "crit" for c in out["checks"])


def test_una_instancia_sin_exporters_se_conoce_pero_sin_monitoreo():
    out = describe_entity("10.0.41.55", _stack({"/ip/10.0.41.55": PARTICIPATION}), _prom({}))
    assert (out["known"], out["kind"], out["status"]) == (True, "host", "unknown")
    assert out["monitored"] == {"host": False, "mongo": False}


def test_una_direccion_que_no_es_nuestra_queda_como_externa():
    def stack(path):
        return {"ip": "8.8.8.8", "found": False, "instances": []}

    out = describe_entity("8.8.8.8", stack, _prom({}))
    assert (out["known"], out["kind"]) == (False, "external")


def test_valida_la_direccion():
    with pytest.raises(ValueError):
        describe_entity('10.0.0.1" or 1', _stack({}), _prom({}))


def test_el_cache_responde_sin_volver_a_preguntar_hasta_que_vence():
    calls = []
    now = [0.0]
    cache = TtlCache(ttl=60, clock=lambda: now[0])

    def load():
        calls.append(1)
        return {"n": len(calls)}

    assert cache.get("a", load) == {"n": 1}
    assert cache.get("a", load) == {"n": 1}
    now[0] = 61
    assert cache.get("a", load) == {"n": 2}


def test_el_estado_es_el_del_momento_de_la_traza_y_tambien_dice_el_de_ahora():
    past = {"node_cpu_seconds_total": [({}, 97.0)]}
    out = describe_entity(
        "10.0.41.55", _stack({"/ip/10.0.41.55": PARTICIPATION}), _prom(HEALTHY_MONGO, past, at=1000.0), at=1000.0
    )
    assert out["at"] == 1000.0
    assert out["status"] == "crit"
    assert any(c["what"] == "cpu" and c["text"] == "CPU 97 %" for c in out["checks"])
    assert out["now"]["status"] == "ok"


def test_sin_momento_es_el_estado_de_ahora_y_no_repite_now():
    out = describe_entity("10.0.41.55", _stack({"/ip/10.0.41.55": PARTICIPATION}), _prom(HEALTHY_MONGO))
    assert out["at"] is None
    assert "now" not in out


def test_si_la_ip_cambio_de_duenio_usa_la_instancia_que_la_tenia_en_ese_momento():
    body = {
        **PARTICIPATION,
        "recent_holders": [
            {
                "name": "mongo-vieja",
                "resource_id": "i-old",
                "attrs": {"instance_type": "t3.large"},
                "first_seen": "2026-11-01T00:00:00+00:00",
                "last_seen": "2026-11-10T00:00:00+00:00",
            },
            {
                "name": "mongo-participation",
                "resource_id": "i-0523",
                "attrs": {"instance_type": "t3.xlarge"},
                "first_seen": "2026-11-10T00:00:00+00:00",
                "last_seen": "2026-11-24T00:00:00+00:00",
            },
        ],
    }
    at = 1793836800.0  # 2026-11-05
    found = instances_for("10.0.41.55", _stack({"/ip/10.0.41.55": body}), at=at)
    assert (found[0]["name"], found[0]["id"], found[0]["type"]) == ("mongo-vieja", "i-old", "t3.large")
    assert instances_for("10.0.41.55", _stack({"/ip/10.0.41.55": body}))[0]["name"] == "mongo-participation"
