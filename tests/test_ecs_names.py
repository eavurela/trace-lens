from trace_lens.ecs_names import EcsNames, pick_ecs_service

PROD = [
    "prod-back-nodeapi",
    "prod-front-juliajs",
    "prod-ms-participation",
    "prod-ms_academic-mcp",
    "prod-front-owner",
    "prod-front-owner-v2",
    "tempo",
    "stage-back-nodeapi",
]


def test_el_servicio_de_la_traza_se_encuentra_en_ecs_con_el_prefijo_del_ambiente():
    assert pick_ecs_service("back-nodeapi", PROD) == "prod-back-nodeapi"
    assert pick_ecs_service("ms-participation", PROD) == "prod-ms-participation"
    # Guión o guión bajo da igual.
    assert pick_ecs_service("ms-academic-mcp", PROD) == "prod-ms_academic-mcp"
    # Nombre en ECS con algo más al final, si es el único que empieza así.
    assert pick_ecs_service("front-julia", PROD) == "prod-front-juliajs"
    # El nombre tal cual (servicios sin prefijo).
    assert pick_ecs_service("tempo", PROD) == "tempo"
    # Exacto antes que "empieza con": front-owner no es front-owner-v2.
    assert pick_ecs_service("front-owner", PROD) == "prod-front-owner"
    assert pick_ecs_service("no-existe", PROD) is None
    assert pick_ecs_service("back-nodeapi", PROD, env="stage") == "stage-back-nodeapi"


def test_si_lazy_conoce_el_servicio_manda_su_id_y_no_se_adivina():
    lazy = {"front-juliav2": "front-juliajs", "front-julia": "front-julia"}
    names = EcsNames(lambda: PROD, lazy_id=lazy.get)
    assert names("front-juliav2") == "prod-front-juliajs"
    # La julia vieja no está en ECS: no se queda con las métricas de la nueva.
    assert names("front-julia") == "front-julia"
    # Lo que Lazy no conoce sigue como antes.
    assert names("ms-academic-mcp") == "prod-ms_academic-mcp"


def test_varios_que_empiezan_igual_no_se_adivina():
    assert pick_ecs_service("front", ["prod-front-a", "prod-front-b"]) is None


def test_la_lista_de_ecs_se_pide_una_vez_y_se_reusa():
    calls = []

    def load():
        calls.append(1)
        return PROD

    names = EcsNames(load, ttl=600, clock=lambda: 0.0)
    assert names("back-nodeapi") == "prod-back-nodeapi"
    assert names("front-julia") == "prod-front-juliajs"
    assert len(calls) == 1


def test_si_stack_lens_falla_se_usa_el_nombre_tal_cual():
    def load():
        raise OSError("caído")

    assert EcsNames(load)("back-nodeapi") == "back-nodeapi"
