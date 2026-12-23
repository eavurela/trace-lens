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
from trace_lens.anatomy_job import AnatomyJob
from trace_lens.anatomy_store import AnatomyStore
from trace_lens.api import create_app
from trace_lens.archive import FaultArchive, S3Bucket
from trace_lens.baseline import Baseline
from trace_lens.brief import BriefService
from trace_lens.callers import find_callers
from trace_lens.chain_service import ChainService
from trace_lens.clients import Deploys, PromClient, TempoClient, get_json
from trace_lens.config import Settings, settings_from_env
from trace_lens.context import service_context
from trace_lens.detect import EndpointStats
from trace_lens.ecs_names import EcsNames
from trace_lens.engine import Engine, run_examine
from trace_lens.entity import TtlCache, describe_entity, instances_for
from trace_lens.explain import NOT_A_CHANGE
from trace_lens.fanout import find_fanout
from trace_lens.faults import FaultStore
from trace_lens.impact import deploy_impact
from trace_lens.legacy import LegacyJob, LegacyStore
from trace_lens.mongo_origin import OriginResolver
from trace_lens.mongo_slow import MongoSlowService, parse_overrides
from trace_lens.red import RedService
from trace_lens.store import Store
from trace_lens.tempo_guard import TempoGuard
from trace_lens.trace_logs import TraceLogs, loki_query_range

log = logging.getLogger("trace_lens")
DAY = 86400


def background_jobs(settings: Settings) -> list[str]:
    """Lo que corre en segundo plano. El detector (cada POLL_SECONDS; 0 = apagado) y la anatomía (cada
    ANATOMY_SECONDS; 0 = apagada), que necesita al detector. Con los dos apagados trace-lens solo responde
    consultas (otra copia hace el trabajo y no se carga dos veces a Prometheus y Tempo)."""
    if settings.poll_seconds <= 0:
        return []
    jobs = ["detector", "anatomy"] if settings.anatomy_seconds > 0 else ["detector"]
    if legacy_hosts(settings) and settings.legacy_seconds > 0:
        jobs.append("legacy")
    return jobs


def legacy_hosts(settings: Settings) -> list[str]:
    return [h.strip() for h in settings.legacy_hosts.split(",") if h.strip()]


class Runner:
    def __init__(self, store: Store, settings: Settings) -> None:
        self._store = store
        self._s = settings
        self.tempo = TempoClient(
            settings.tempo_url,
            settings.tempo_host_header,
            TempoGuard(settings.tempo_max_concurrent, settings.tempo_wait_seconds),
            settings.tempo_search_timeout_seconds,
            settings.tempo_trace_timeout_seconds,
        )
        self.lazy_ids = _lazy_ids(settings.stack_lens_url)
        self.ecs_names = EcsNames(lambda: _ecs_service_names(settings.stack_lens_url), lazy_id=self.lazy_ids)
        self.deploys = Deploys(settings.lazy_url, settings.lazy_token, settings.stack_lens_url, ecs_name=self.ecs_names)
        self.prom = PromClient(settings.prometheus_url)
        self.baseline = Baseline(settings.db_path, self.prom.query)
        self._engine = Engine(store, self.prom, self.tempo, self.deploys, settings, baseline=self.baseline)
        self._state: dict[str, Any] = {"last_run": None, "last_error": None, "last_stats": None}
        self._last_prune = 0.0
        self.anatomy_store = AnatomyStore(settings.db_path)
        self._anatomy = AnatomyJob(self.anatomy_store, self.tempo, settings.anatomy_sample)
        self._anatomy_state: dict[str, Any] = {"last_run": None, "last_error": None, "last_stats": None}
        self.legacy_store = LegacyStore(settings.db_path)
        self._legacy_state: dict[str, Any] = {"last_run": None, "last_error": None, "last_stats": None}
        self.brief = BriefService(
            store,
            self.anatomy_store,
            self.prom.query,
            self.deploys,
            self.stats,
            settings.window_seconds,
            name_of=_instance_namer(settings.stack_lens_url),
        )

    def stats(self) -> list[EndpointStats]:
        return self._engine.last_stats

    def status(self) -> dict[str, Any]:
        return {
            "detector": dict(self._state),
            "anatomy": dict(self._anatomy_state),
            "legacy": dict(self._legacy_state),
            "tempo": self.tempo.guard.stats(),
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
        jobs = background_jobs(self._s)
        if "detector" in jobs:
            threading.Thread(target=self._loop, name="detector", daemon=True).start()
        else:
            log.info("detector apagado (POLL_SECONDS=0): solo se sirven consultas")
        if "anatomy" in jobs:
            threading.Thread(target=self._anatomy_loop, name="anatomy", daemon=True).start()
        if "legacy" in jobs:
            threading.Thread(target=self._legacy_loop, name="legacy", daemon=True).start()

    def _legacy_loop(self) -> None:
        job = LegacyJob(self.legacy_store, self.tempo, legacy_hosts(self._s))
        while True:
            try:
                stats = job.run(self._s.legacy_seconds)
                self.legacy_store.prune(time.time() - self._s.legacy_retention_days * DAY)
                self._legacy_state.update(last_stats=stats, last_error=None)
            except Exception as exc:  # noqa: BLE001 - el loop no muere; el error queda en /health
                log.exception("falló la muestra de tráfico a la EC2 vieja")
                self._legacy_state["last_error"] = f"{type(exc).__name__}: {exc}"
            finally:
                self._legacy_state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            time.sleep(self._s.legacy_seconds)

    def _anatomy_loop(self) -> None:
        # Espera la primera lectura de Prometheus del detector: de ahí salen los endpoints.
        while not self._engine.last_stats:
            time.sleep(10)
        while True:
            try:
                active = {
                    (i["service"], i["endpoint"])
                    for i in self._store.insights(state="active", limit=500)
                    if i["span_kind"] == "server"
                }
                stats = self._anatomy.run(self._engine.last_stats, active, self._s.anatomy_endpoints)
                self.anatomy_store.prune(time.time() - self._s.anatomy_retention_days * DAY)
                self._anatomy_state.update(last_stats=stats, last_error=None)
            except Exception as exc:  # noqa: BLE001 - el loop no muere; el error queda en /health
                log.exception("falló la anatomía")
                self._anatomy_state["last_error"] = f"{type(exc).__name__}: {exc}"
            finally:
                self._anatomy_state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            time.sleep(self._s.anatomy_seconds)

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


def _instance_namer(stack_lens_url: str) -> Callable[[str], str | None] | None:
    """IP → nombre de la instancia EC2 según stack-lens, con 10 minutos de cache."""
    if not stack_lens_url:
        return None
    cache = TtlCache(ttl=600)

    def stack_get(path: str) -> dict[str, Any]:
        return get_json(f"{stack_lens_url}{path}", timeout=30)

    def name_of(ip: str) -> str | None:
        found = cache.get(ip, lambda: instances_for(ip, stack_get))
        return found[0].get("name") if found else None

    return name_of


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


def _originer(settings: Settings, runner: Runner) -> Callable[[str, str, float], dict[str, Any]] | None:
    """IP de origen de una consulta lenta → servicio (stack-lens + Tempo), con 10 minutos de cache."""
    if not settings.stack_lens_url:
        return None

    def ip_body(ip: str) -> dict[str, Any]:
        return get_json(f"{settings.stack_lens_url}/ip/{ip}", timeout=30)

    vpn = frozenset(ip.strip() for ip in settings.vpn_nat_ips.split(",") if ip.strip())

    def vpn_user(remote: str, at: float) -> dict[str, Any] | None:
        """Quién tenía ese ip:puerto del NAT de la VPN en ese momento (vpn-lens /attribute)."""
        if not settings.vpn_lens_url:
            return None
        body = get_json(f"{settings.vpn_lens_url}/attribute", {"remote": remote, "at": int(at)}, timeout=30)
        matches = body.get("matches") or []
        return matches[0] if matches else None

    return OriginResolver(ip_body, runner.tempo, runner.ecs_names, TtlCache(ttl=600), vpn, vpn_user).origin


def _chainer(settings: Settings, runner: Runner, store: Store) -> ChainService:
    """La cadena de una falla: Tempo, el grafo de servicios, deploys, hallazgos y, si está, code-lens."""
    code = None
    if settings.code_lens_url:

        def code(path: str, params: dict[str, Any]) -> Any:
            return get_json(f"{settings.code_lens_url}/{path}", params, timeout=20)

    return ChainService(
        runner.tempo.trace,
        runner.prom.query,
        runner.deploys,
        store,
        code,
        _describer(settings),
        runner.tempo.search_body,
    )


def _code_get(settings: Settings) -> Callable[[str, dict[str, Any]], Any] | None:
    """code-lens para el panel (\"Investigar con IA\"): leer código y buscar símbolos."""
    if not settings.code_lens_url:
        return None

    def get(path: str, params: dict[str, Any]) -> Any:
        return get_json(f"{settings.code_lens_url}/{path}", params, timeout=20)

    return get


def _lazy_ids(stack_lens_url: str) -> Callable[[str], str | None]:
    """Nombre en las trazas → id del servicio en Lazy (front-juliav2 = front-juliajs), de stack-lens
    `/lazy/repos` guardado 10 min. None si Lazy no lo conoce."""
    cache: dict[str, Any] = {"at": None, "map": {}}
    lock = threading.Lock()

    def lazy_id(service: str) -> str | None:
        if not stack_lens_url:
            return None
        with lock:
            if cache["at"] is None or time.monotonic() - cache["at"] > 600:
                try:
                    services = get_json(f"{stack_lens_url}/lazy/repos", timeout=30).get("services") or {}
                    cache["map"] = {k: v.get("service_id") for k, v in services.items() if isinstance(v, dict)}
                except (OSError, ValueError, AttributeError):
                    pass  # stack-lens caído: queda lo último (o el nombre tal cual)
                cache["at"] = time.monotonic()
            return cache["map"].get(service)

    return lazy_id


def _trace_logs(settings: Settings, job_of: Callable[[str], str | None]) -> TraceLogs | None:
    """Logs alrededor de una traza. El job de Loki es el id del servicio en Lazy: para uno renombrado en las
    trazas (front-juliav2 = front-juliajs) lo dice stack-lens `/lazy/repos` (guardado 10 min)."""
    if not settings.loki_url:
        return None
    return TraceLogs(loki_query_range(get_json, settings.loki_url, settings.loki_tenant), job_of)


def _stack_get(settings: Settings) -> Callable[[str, dict[str, Any]], Any] | None:
    """Lecturas de stack-lens para la pantalla de Clusters (la vista de nodos tarda ~10 s)."""
    if not settings.stack_lens_url:
        return None

    def get(path: str, params: dict[str, Any]) -> Any:
        return get_json(f"{settings.stack_lens_url}{path}", params or None, timeout=90)

    return get


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = settings_from_env()
    store = Store(settings.db_path)
    runner = Runner(store, settings)
    runner.start()
    faults = FaultStore(os.path.join(os.path.dirname(settings.db_path) or ".", "faults.db"))
    archive = None
    if settings.faults_bucket:
        archive = FaultArchive(faults, S3Bucket(settings.faults_bucket, settings.aws_region))
        threading.Thread(target=archive.loop, args=(settings.archive_seconds,), name="archive", daemon=True).start()
    else:
        log.info("sin FAULTS_BUCKET: el registro de fallas no se archiva en S3")
    uvicorn.run(
        create_app(
            store,
            runner.status,
            lambda svc, ep, kind, start, end, limit, route=None: run_examine(
                runner.tempo, svc, ep, kind, start, end, limit, route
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
            runner.brief,
            _originer(settings, runner),
            _stack_get(settings),
            _chainer(settings, runner, store),
            _code_get(settings),
            _trace_logs(settings, runner.lazy_ids),
            faults,
            archive,
            runner.legacy_store,
            RedService(runner.stats, runner.baseline, settings.window_seconds),
        ),
        host=os.getenv("TRACE_LENS_HOST", "0.0.0.0"),
        port=int(os.getenv("TRACE_LENS_PORT", "7500")),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
