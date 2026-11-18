from fastapi.testclient import TestClient

from trace_lens.accumulation import cluster_accumulation, floor_trend
from trace_lens.api import create_app
from trace_lens.store import Store

MIB = 2**20
H = 3600
NOW = 1_800_000_000


# --- floor_trend: el piso horario (lo que queda después de cada GC) de una tarea ------------------


def test_floor_that_keeps_rising_accumulates():
    floors = [200 + 6 * h for h in range(30)]  # +6 MiB/h, sin bajar nunca
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "acumula"
    assert 5.5 <= t["slope_last"] <= 6.5
    assert t["growth"] == 174


def test_noisy_leak_still_accumulates():
    floors = [200 + 3 * h + (2 if h % 3 == 0 else 0) for h in range(30)]  # sube con ruido
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "acumula"


def test_step_at_the_end_is_not_accumulation():
    floors = [61.0] * 26 + [82.0, 82.0]  # parejo y un escalón en la última hora (front-tenant-config)
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] != "acumula"


def test_plateau_with_one_jump_in_the_tail_is_not_accumulation():
    floors = [232, 236, 250, 251, 253] + [253] * 20 + [255, 259, 256, 253, 261, 307, 313]
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] != "acumula"


def test_less_than_a_day_is_few_data():
    floors = [200 + 6 * h for h in range(20)]
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "pocos_datos"


def test_warm_up_that_flattens_is_not_a_leak():
    floors = [120, 160, 190, 205, 210] + [211, 212] * 12
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "se_estabiliza"


def test_memory_that_follows_traffic_and_goes_back_down_is_stable():
    day = [150, 160, 180, 210, 240, 250, 240, 210, 180, 160, 150, 150] * 2
    t = floor_trend(day, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "estable"


def test_rising_with_a_big_drop_in_between_is_not_accumulation():
    floors = [200 + 5 * h for h in range(12)] + [150 + 5 * h for h in range(14)]
    t = floor_trend(floors, min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] != "acumula"


def test_too_few_hours_is_few_data():
    t = floor_trend([100, 120, 140], min_slope=1.0, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "pocos_datos"


def test_small_absolute_growth_does_not_count():
    floors = [10 + 0.2 * h for h in range(30)]  # sube parejo pero son 6 MiB en total
    t = floor_trend(floors, min_slope=0.1, min_growth=20, min_growth_ratio=0.15)
    assert t["verdict"] == "estable"


# --- cluster_accumulation: Prometheus hace los pisos horarios, acá se juzga cada tarea ----------------


def series(family, task, values, container="app", start=NOW - 30 * H):
    return {
        "metric": {"ecs_task_family": family, "ecs_container_name": container, "ecs_task_arn": task},
        "values": [[start + i * H, str(v)] for i, v in enumerate(values)],
    }


def instant(family, task, value, container="app"):
    return {
        "metric": {"ecs_task_family": family, "ecs_container_name": container, "ecs_task_arn": task},
        "value": [NOW, str(value)],
    }


class FakeProm:
    def __init__(self, ranges, instants):
        self.ranges = ranges
        self.instants = instants
        self.seen = []

    def query_range(self, query, start, end, step):
        self.seen.append(query)
        return next((v for k, v in self.ranges.items() if k in query), [])

    def query(self, query):
        self.seen.append(query)
        return next((v for k, v in self.instants.items() if k in query), [])


def leaky_prom():
    leak = [(200 + 8 * h) * MIB for h in range(31)]  # 8 MiB/h
    flat = [(150 + (h % 2)) * MIB for h in range(31)]
    cpu_flat = [0.010 + 0.001 * (h % 2) for h in range(31)]  # 10 millicores
    cpu_rising = [0.010 + 0.004 * h for h in range(31)]  # +4 millicores/h
    return FakeProm(
        ranges={
            "container_memory_usage_total_bytes": [
                series("fepp-prod-ms-leaky", "t1", leak),
                series("fepp-prod-ms-leaky", "t2", leak),
                series("fepp-prod-ms-ok", "t3", flat),
                series("fepp-prod-ms-new", "t4", flat[:3], start=NOW - 3 * H),
            ],
            "container_cpu_usage_nanoseconds_total": [
                series("fepp-prod-ms-leaky", "t1", cpu_flat),
                series("fepp-prod-ms-leaky", "t2", cpu_flat),
                series("fepp-prod-ms-ok", "t3", cpu_rising),
            ],
        },
        instants={
            "container_memory_usage_limit_bytes": [
                instant("fepp-prod-ms-leaky", "t1", 512 * MIB),
                instant("fepp-prod-ms-leaky", "t2", 512 * MIB),
                instant("fepp-prod-ms-ok", "t3", 512 * MIB),
            ],
            "container_memory_usage_total_bytes": [
                instant("fepp-prod-ms-leaky", "t1", 300 * MIB),
                instant("fepp-prod-ms-leaky", "t2", 300 * MIB),
                instant("fepp-prod-ms-ok", "t3", 151 * MIB),
            ],
            "container_restarts_total": [instant("fepp-prod-ms-leaky", "t1", 2)],
        },
    )


def test_cluster_ranks_the_leaky_service_first_with_time_to_limit():
    prom = leaky_prom()
    out = cluster_accumulation(prom, "prod-cluster", hours=48, now=NOW)
    assert out["cluster"] == "prod-cluster"
    first = out["services"][0]
    assert first["service"] == "fepp-prod-ms-leaky"
    assert first["memory"]["verdict"] == "acumula"
    assert first["memory"]["tasks"] == 2 and first["memory"]["accumulating"] == 2
    assert 7 <= first["memory"]["mib_per_hour"] <= 9
    # (512 - 300) MiB a 8 MiB/h
    assert 24 <= first["memory"]["hours_to_limit"] <= 29
    assert first["restarts"] == 2
    assert all('ecs_cluster_name="prod-cluster"' in q for q in prom.seen)


def test_cpu_floor_that_keeps_rising_is_flagged():
    out = cluster_accumulation(leaky_prom(), "prod-cluster", hours=48, now=NOW)
    ok = next(s for s in out["services"] if s["service"] == "fepp-prod-ms-ok")
    assert ok["memory"]["verdict"] == "estable"
    assert ok["cpu"]["verdict"] == "acumula"
    assert 3 <= ok["cpu"]["millicores_per_hour"] <= 5


def test_short_lived_tasks_say_few_data_and_summary_counts():
    out = cluster_accumulation(leaky_prom(), "prod-cluster", hours=48, now=NOW)
    new = next(s for s in out["services"] if s["service"] == "fepp-prod-ms-new")
    assert new["memory"]["verdict"] == "pocos_datos"
    assert out["summary"] == {"acumula": 2, "pocos_datos": 1, "services": 3}


# --- API ---------------------------------------------------------------------------------------------


def test_api_validates_cluster_and_hours():
    seen = []

    def accumulator(cluster, hours):
        seen.append((cluster, hours))
        return {"cluster": cluster, "services": []}

    client = TestClient(create_app(Store(":memory:"), accumulator=accumulator))
    assert client.get("/accumulation", params={"cluster": "prod-cluster", "hours": 48}).status_code == 200
    assert seen == [("prod-cluster", 48)]
    assert client.get("/accumulation", params={"cluster": 'a"}'}).status_code == 422
    assert client.get("/accumulation", params={"cluster": "prod-cluster", "hours": 12}).status_code == 422
    client.get("/accumulation", params={"cluster": "prod-cluster"})
    assert seen[-1] == ("prod-cluster", 48)


def test_api_without_prometheus_is_503():
    client = TestClient(create_app(Store(":memory:")))
    assert client.get("/accumulation", params={"cluster": "prod-cluster"}).status_code == 503
