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


def _prom(values):
    """PromQL -> resultado; cada clave es un pedazo que tiene que estar en la consulta."""

    def query(expr):
        for needle, result in values.items():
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
