"""Punto de entrada: el detector corre cada ``poll_seconds`` en un hilo y la API sirve los hallazgos."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

import uvicorn

from trace_lens.accumulation import cluster_accumulation
from trace_lens.api import create_app
from trace_lens.callers import find_callers
from trace_lens.clients import Deploys, PromClient, TempoClient, get_json
from trace_lens.config import Settings, settings_from_env
from trace_lens.context import service_context
from trace_lens.ecs_names import EcsNames
from trace_lens.engine import Engine, run_examine
from trace_lens.entity import TtlCache, describe_entity, instances_for
from trace_lens.explain import NOT_A_CHANGE
from trace_lens.fanout import find_fanout
from trace_lens.impact import deploy_impact
from trace_lens.mongo_slow import MongoSlowService, parse_overrides
from trace_lens.store import Store

log = logging.getLogger("trace_lens")
DAY = 86400


class Runner:
    def __init__(self, store: Store, settings: Settings) -> None:
        self._store = store
        self._s = settings
        self.tempo = TempoClient(settings.tempo_url, settings.tempo_host_header)
        self.ecs_names = EcsNames(lambda: _ecs_service_names(settings.stack_lens_url))
        self.deploys = Deploys(
            settings.lazy_url, settings.lazy_token, settings.stack_lens_url, ecs_name=self.ecs_names
        )
        self.prom = PromClient(settings.prometheus_url)
        self._engine = Engine(store, self.prom, self.tempo, self.deploys, settings)
        self._state: dict[str, Any] = {"last_run": None, "last_error": None, "last_stats": None}
        self._last_prune = 0.0

    def status(self) -> dict[str, Any]:
        return {
            "detector": dict(self._state),
            "sources": {
                "lazy": bool(self._s.lazy_url and self._s.lazy_token),
                "stack_lens": bool(self._s.stack_lens_url),
            },
        }

    def impact(self, service: str, at: float | None, minutes: int) -> dict[str, Any]:
        """Antes y después del deploy en ``at`` (o del último de 24 h que cambió algo: ni un build ni un
        escalado o reinicio con el mismo código)."""
        now = time.time()
        found = [d for d in self.deploys(service, now - DAY, now) if "build" not in d.source]
        if at is None:
            changes = [d for d in found if d.kind not in NOT_A_CHANGE]
            if not changes:
                raise LookupError(f"{service} no tuvo deploys que cambiaran código o configuración en 24 h")
            deploy = max(changes, key=lambda d: d.at)
        else:
            near = [d for d in found if abs(d.at - at) <= 600]
            deploy = min(near, key=lambda d: abs(d.at - at)) if near else None
        return deploy_impact(self.prom.query, self.tempo, service, deploy.at if deploy else at, deploy, minutes)

    def start(self) -> None:
        threading.Thread(target=self._loop, name="detector", daemon=True).start()

    def _loop(self) -> None:
        while True:
            self._tick()
            time.sleep(self._s.poll_seconds)

    def _tick(self) -> None:
        try:
            stats = self._engine.run_once()
            self._state.update(last_stats=stats, last_error=None)
            if time.time() - self._last_prune > DAY:
                self._store.prune(before=time.time() - self._s.retention_days * DAY)
                self._last_prune = time.time()
        except Exception as exc:  # noqa: BLE001 - el loop no muere; el error queda en /health
            log.exception("falló la detección")
            self._state["last_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            self._state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _ecs_service_names(stack_lens_url: str) -> list[str]:
    """Los servicios ECS que conoce stack-lens (todos, no solo los con problemas)."""
    if not stack_lens_url:
        return []
    rows = get_json(f"{stack_lens_url}/ecs/services", {"problems": "false"}, timeout=30)
    return [str(r["name"]) for r in rows if isinstance(r, dict) and r.get("name")]


def _describer(settings: Settings) -> Callable[[str, float | None], dict[str, Any]] | None:
    """Qué hay detrás de una dirección (stack-lens + exporters), con un minuto de cache por dirección."""
    if not settings.stack_lens_url or not settings.infra_prometheus_url:
        return None
    infra = PromClient(settings.infra_prometheus_url)
    cache = TtlCache(ttl=60)

    def stack_get(path: str) -> dict[str, Any]:
        return get_json(f"{settings.stack_lens_url}{path}", timeout=30)

    def describe(address: str, at: float | None) -> dict[str, Any]:
        # Mismo minuto, misma respuesta: el mapa pide las direcciones de una traza juntas.
        key = f"{address}|{round(at / 60) if at is not None else 'now'}"
        return cache.get(key, lambda: describe_entity(address, stack_get, infra.query, at))

    return describe


def _mongo_slow(settings: Settings, tempo: TempoClient) -> MongoSlowService | None:
    """mongo-analyzer + de qué instancia es cada dirección (stack-lens) + Tempo, con cache."""
    if not settings.mongo_analyzer_url or not settings.stack_lens_url:
        return None

    def analyzer(path: str, params: dict[str, Any]) -> Any:
        return get_json(f"{settings.mongo_analyzer_url}{path}", params or None, timeout=90)

    def stack_get(path: str) -> dict[str, Any]:
        return get_json(f"{settings.stack_lens_url}{path}", timeout=30)

    def instance_of(address: str) -> str | None:
        found = instances_for(address, stack_get)
        return found[0].get("name") if found else None

    return MongoSlowService(
        analyzer, parse_overrides(settings.mongo_source_overrides), instance_of, tempo, TtlCache(ttl=300)
    )


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    settings = settings_from_env()
    store = Store(settings.db_path)
    runner = Runner(store, settings)
    runner.start()
    uvicorn.run(
        create_app(
            store,
            runner.status,
            lambda svc, ep, kind, start, end, limit: run_examine(
                runner.tempo, svc, ep, kind, start, end, limit
            ),
            lambda svc, start, end: service_context(
                runner.deploys, settings.stack_lens_url, svc, start, end, runner.ecs_names
            ),
            runner.impact,
            lambda cluster, hours: cluster_accumulation(runner.prom, cluster, hours, time.time()),
            lambda address, start, end, limit: find_callers(runner.tempo, address, start, end, limit),
            lambda addresses, start, end, limit: find_fanout(runner.tempo, addresses, start, end, limit),
            _describer(settings),
            _mongo_slow(settings, runner.tempo),
        ),
        host=os.getenv("TRACE_LENS_HOST", "0.0.0.0"),
        port=int(os.getenv("TRACE_LENS_PORT", "7500")),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
