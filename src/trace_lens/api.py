"""API de lectura de los hallazgos."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, Literal

from fastapi import Body, FastAPI, HTTPException, Path, Query
from pydantic import BaseModel, Field

from trace_lens.examine import ROUTE
from trace_lens.faults import marked_signal
from trace_lens.guide import guide_for
from trace_lens.store import Store
from trace_lens.ticket import build_ticket

NAME = r"^[\w .:/{}@*,=+-]{1,200}$"
Service = Annotated[str | None, Query(pattern=NAME)]
#: (servicio, endpoint, span_kind, desde, hasta, trazas por muestra, ruta o None) -> resumen de /examine.
Examiner = Callable[..., dict[str, Any]]
#: (servicio, desde, hasta) -> deploys y CPU/memoria de ECS del servicio.
Contexter = Callable[[str, float, float], dict[str, Any]]
#: (servicio, momento del deploy o None para el último, minutos por ventana) -> antes y después.
Impacter = Callable[[str, float | None, int], dict[str, Any]]
#: (cluster, horas) -> servicios que acumulan memoria o CPU.
Accumulator = Callable[[str, int], dict[str, Any]]
CLUSTER = r"^[\w-]{1,100}$"
#: (dirección, desde, hasta, trazas de muestra) -> servicios que llaman a esa dirección.
Caller = Callable[[str, float, float, int], dict[str, Any]]
#: Servicio o repo de code-lens (`ms-auth`, `uis/attendace-orq`).
log = logging.getLogger("trace_lens.api")
CODE_NAME = r"^[\w.@/-]{1,120}$"
SHA = r"^[0-9a-fA-F]{7,40}$"
ADDRESS = r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$"
#: (direcciones de un cluster, desde, hasta, trazas de muestra) -> llamadas por endpoint raíz.
Fanner = Callable[[list[str], float, float, int], dict[str, Any]]
#: (dirección, momento o None para ahora) -> qué instancia es y cómo estaba (exporters de infraestructura).
Describer = Callable[[str, float | None], dict[str, Any]]
#: Hasta cuándo atrás se puede pedir el estado de una dirección (retención del Prometheus de infraestructura).
ENTITY_MAX_AGE_S = 30 * 24 * 3600
#: base.colección de Mongo.
NAMESPACE = r"^[\w-]{1,64}\.[\w.-]{1,120}$"
SOURCE = r"^[\w-]{1,64}$"
#: (IP de origen, base.colección, momento, puerto o None) -> qué servicio (o qué persona, por la VPN)
#: hizo una consulta lenta de Mongo.
Originer = Callable[[str, str, float, int | None], dict[str, Any]]
#: (ruta de stack-lens, parámetros) -> su respuesta. Solo para la pantalla de Clusters (ver /clusters).
StackGet = Callable[[str, dict[str, Any]], Any]
#: Nombre de cluster ECS (lo mismo que valida stack-lens).
CLUSTER_NAME = r"^[A-Za-z0-9_-]{1,255}$"
#: "ip[:puerto]|base.colección|epoch" de una consulta del log lento.
ORIGIN_KEY = r"^\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\|[\w-]{1,64}\.[\w.-]{1,120}\|\d{9,11}$"
#: Una lista de Mongo lento trae hasta 50 consultas.
MAX_ORIGIN_KEYS = 60


class MongoSpan(BaseModel):
    """Un span de Mongo de una traza: a qué servidor y colección fue y cuándo empezó y terminó (ms)."""

    key: str = Field(max_length=64)
    address: str = Field(pattern=ADDRESS)
    ns: str = Field(pattern=NAMESPACE)
    start_ms: float = Field(ge=0)
    end_ms: float = Field(ge=0)


class MongoSpans(BaseModel):
    spans: list[MongoSpan] = Field(min_length=1, max_length=30)


FAULT_KEY = r"^[0-9a-f]{16}$"


class FaultStatus(BaseModel):
    status: str = Field(pattern=r"^(abierta|esperable|ruido|resuelta)$")
    by: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=500)


class FaultTicket(BaseModel):
    key: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,19}-\d{1,9}$")
    url: str = Field(pattern=r"^https://[\w.-]+/browse/[A-Z][A-Z0-9]{1,19}-\d{1,9}$")
    project: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,19}$")
    by: str = Field(min_length=1, max_length=120)


class FaultAnalysis(BaseModel):
    investigation_id: str = Field(pattern=r"^[\w-]{1,64}$")
    trace_id: str = Field(pattern=r"^[0-9a-fA-F]{32}$")
    model: str = Field(default="", max_length=120)
    cost_usd: float = Field(default=0, ge=0, le=100)
    answer: str = Field(min_length=1, max_length=60_000)
    created_at: float = Field(gt=1_000_000_000)


def create_app(
    store: Store,
    status: Callable[[], dict[str, Any]] | None = None,
    examiner: Examiner | None = None,
    contexter: Contexter | None = None,
    impacter: Impacter | None = None,
    accumulator: Accumulator | None = None,
    caller: Caller | None = None,
    fanner: Fanner | None = None,
    describer: Describer | None = None,
    mongo: Any | None = None,
    briefer: Any | None = None,
    originer: Originer | None = None,
    stack_get: StackGet | None = None,
    chainer: Any | None = None,
    code_get: Callable[[str, dict[str, Any]], Any] | None = None,
    logs: Any | None = None,
    faults: Any | None = None,
    archive: Any | None = None,
    legacy: Any | None = None,
    red: Any | None = None,
) -> FastAPI:
    app = FastAPI(title="trace-lens", version="0.1.0")

    def code_lens(path: str, params: dict[str, Any]) -> Any:
        """Reenvía a code-lens. Los errores vuelven con su código y un detalle corto, sin la URL interna."""
        if code_get is None:
            raise HTTPException(503, "code-lens no está configurado (CODE_LENS_URL)")
        try:
            return code_get(path, {k: v for k, v in params.items() if v is not None})
        except urllib.error.HTTPError as exc:
            try:
                detail = str(json.loads(exc.read().decode("utf-8")).get("detail", ""))[:300]
            except (ValueError, AttributeError, OSError):
                detail = ""
            raise HTTPException(exc.code if 400 <= exc.code < 500 else 502, detail or f"code-lens {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(502, f"code-lens no respondió: {type(exc).__name__}") from exc

    @app.get("/code/source")
    def code_source(
        service: Annotated[str, Query(pattern=CODE_NAME)],
        path: Annotated[str, Query(min_length=1, max_length=300)],
        line: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
        before: Annotated[int, Query(ge=0, le=40)] = 10,
        after: Annotated[int, Query(ge=0, le=80)] = 20,
        commit: Annotated[str | None, Query(pattern=SHA)] = None,
    ) -> Any:
        """Unas líneas de un archivo del repo de un servicio, en un commit (code-lens `/source`)."""
        return code_lens(
            "source",
            {"service": service, "path": path, "line": line, "before": before, "after": after, "commit": commit},
        )

    @app.get("/code/find")
    def code_find(
        term: Annotated[str, Query(min_length=1, max_length=200)],
        repo: Annotated[str | None, Query(pattern=CODE_NAME)] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> Any:
        """Dónde está un símbolo (code-lens `/find`, índice de agentreviewer)."""
        return code_lens("find", {"term": term, "repo": repo, "limit": limit})

    @app.get("/code/search")
    def code_search(
        service: Annotated[str, Query(pattern=CODE_NAME)],
        text: Annotated[str, Query(min_length=3, max_length=120)],
        commit: Annotated[str | None, Query(pattern=SHA)] = None,
        limit: Annotated[int, Query(ge=1, le=60)] = 30,
    ) -> Any:
        """Dónde aparece un texto literal en el repo de un servicio (code-lens `/search`)."""
        return code_lens("search", {"service": service, "text": text, "commit": commit, "limit": limit})

    @app.get("/code/handler")
    def code_handler(
        service: Annotated[str, Query(pattern=CODE_NAME)],
        endpoint: Annotated[str, Query(min_length=1, max_length=300)],
        commit: Annotated[str | None, Query(pattern=SHA)] = None,
    ) -> Any:
        """Dónde se declara un endpoint (`POST /a/{id}`) en el repo de un servicio (code-lens `/handler`)."""
        return code_lens("handler", {"service": service, "endpoint": endpoint, "commit": commit})

    @app.get("/code/resolve")
    def code_resolve(service: Annotated[str, Query(pattern=CODE_NAME)]) -> Any:
        """El repo de un servicio (code-lens `/resolve`)."""
        return code_lens("resolve", {"service": service})

    @app.get("/logs")
    def service_logs(
        service: Annotated[str, Query(pattern=CODE_NAME)],
        at: Annotated[float, Query(gt=1_000_000_000)],
        before: Annotated[float, Query(ge=0, le=60)] = 5,
        after: Annotated[float, Query(ge=0, le=60)] = 10,
        trace_id: Annotated[str | None, Query(pattern=r"^[0-9a-fA-F]{32}$")] = None,
        env: Annotated[str, Query(pattern=r"^(prod|stage|dev)$")] = "prod",
        limit: Annotated[int, Query(ge=1, le=60)] = 40,
    ) -> dict[str, Any]:
        """Errores y avisos de un servicio alrededor de un momento (lazy-loki), y las líneas que nombran la traza.
        Ventana de segundos, sin colores ni datos sensibles, repetidas agrupadas. Para \"Investigar con IA\"."""
        if logs is None:
            raise HTTPException(503, "Loki no está configurado (LOKI_URL)")
        try:
            return logs.around(
                service,
                at,
                before=before,
                after=after,
                trace_id=trace_id.lower() if trace_id else None,
                env=env,
                limit=limit,
            )
        except OSError as exc:
            raise HTTPException(502, f"Loki no respondió: {type(exc).__name__}") from exc

    @app.get("/traces/{trace_id}/chain")
    def trace_chain(
        trace_id: Annotated[str, Path(pattern=r"^[0-9a-fA-F]{16,32}$")],
        span: Annotated[str | None, Query(pattern=r"^[0-9a-fA-F]{16}$")] = None,
        code: bool = True,
    ) -> dict[str, Any]:
        """La cadena de una falla: de la raíz al span (o a donde nace el error) y hacia abajo, con las
        llamadas entre servicios, excepciones y frames, el patrón de cada llamada que falló, deploys,
        hallazgos, código (code-lens) y señales que separan causas. Base de \"Investigar con IA\"."""
        if chainer is None:
            raise HTTPException(503, "cadena no configurada")
        try:
            ch = chainer.chain(trace_id.lower(), span.lower() if span else None, code)
        except OSError as exc:
            raise HTTPException(502, f"Tempo no respondió: {type(exc).__name__}") from exc
        if faults is not None and ch.get("signature"):
            try:
                faults.observe(ch)
                marked = marked_signal(faults.status(ch["signature"]["key"]))
                if marked:
                    ch["signals"] = [*(ch.get("signals") or []), marked]
                    ch["guide"] = guide_for(ch)
            except Exception:  # noqa: BLE001 - el registro no puede romper la cadena
                log.exception("registro de fallas")
        return ch

    def _faults() -> Any:
        if faults is None:
            raise HTTPException(503, "registro de fallas no configurado")
        return faults

    @app.get("/faults/archive")
    def faults_archive() -> dict[str, Any]:
        """Estado del archivo en S3: cuándo corrió, el último error y cuánto queda por subir."""
        store = _faults()
        return {
            "enabled": archive is not None,
            **(archive.state if archive is not None else {}),
            "pending_analyses": len(store.pending_archive(limit=1000)),
            "pending_faults": len(store.pending_faults(limit=1000)),
        }

    @app.post("/faults/archive/run")
    def faults_archive_run() -> dict[str, Any]:
        """Sube ya lo pendiente (sin esperar a la próxima vuelta)."""
        if archive is None:
            raise HTTPException(503, "archivo no configurado (FAULTS_BUCKET)")
        return {**archive.run_once(), "last_error": archive.state.get("last_error")}

    @app.post("/faults/restore")
    def faults_restore() -> dict[str, Any]:
        """Reconstruye el registro desde S3: carga las fallas e investigaciones que falten, sin pisar nada."""
        if archive is None:
            raise HTTPException(503, "archivo no configurado (FAULTS_BUCKET)")
        try:
            return archive.restore()
        except Exception as exc:  # noqa: BLE001 - S3 o permisos
            raise HTTPException(502, f"S3: {type(exc).__name__}: {str(exc)[:200]}") from exc

    @app.get("/faults")
    def faults_list(
        service: Annotated[str | None, Query(pattern=CODE_NAME)] = None,
        status: Annotated[str | None, Query(pattern=r"^(abierta|esperable|ruido|resuelta)$")] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 200,
    ) -> dict[str, Any]:
        """Fallas registradas (una por firma), las más recientes primero, con su riesgo y estado."""
        return {"faults": _faults().list(service=service, status=status, limit=limit)}

    @app.get("/faults/{key}")
    def fault_get(key: Annotated[str, Path(pattern=FAULT_KEY)]) -> dict[str, Any]:
        """Una falla con sus investigaciones."""
        found = _faults().get(key)
        if found is None:
            raise HTTPException(404, "falla no registrada")
        return found

    @app.patch("/faults/{key}")
    def fault_status(key: Annotated[str, Path(pattern=FAULT_KEY)], body: FaultStatus) -> dict[str, Any]:
        """Cambia el estado (lo hace una persona desde el panel)."""
        try:
            _faults().set_status(key, body.status, by=body.by, note=body.note)
        except KeyError as exc:
            raise HTTPException(404, "falla no registrada") from exc
        return _faults().get(key)

    @app.post("/faults/{key}/analysis")
    def fault_analysis(key: Annotated[str, Path(pattern=FAULT_KEY)], body: FaultAnalysis) -> dict[str, Any]:
        """Guarda una investigación de IA de esa falla (la manda el panel al terminar)."""
        try:
            _faults().add_analysis(key, **body.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "falla no registrada") from exc
        return {"ok": True}

    @app.get("/faults/{key}/ticket")
    def fault_ticket_preview(
        key: Annotated[str, Path(pattern=FAULT_KEY)],
        trace_link: Annotated[str, Query(max_length=300, pattern=r"^(https?://[^\s]*\{trace\}[^\s]*)?$")] = "",
        by: Annotated[str, Query(max_length=120)] = "",
    ) -> dict[str, Any]:
        """El ticket de Jira de la falla, listo para revisar y crear (título, prioridad, etiquetas, descripción
        en markdown con el bloque «Para tu agente»), y el ticket ya creado si lo hay."""
        fault = _faults().get(key)
        if fault is None:
            raise HTTPException(404, "falla no registrada")
        return {"existing": fault.get("ticket"), **build_ticket(fault, trace_link=trace_link, created_by=by)}

    @app.put("/faults/{key}/ticket")
    def fault_ticket_set(key: Annotated[str, Path(pattern=FAULT_KEY)], body: FaultTicket) -> dict[str, Any]:
        """Guarda el ticket de Jira que se creó para la falla (uno por firma)."""
        try:
            _faults().set_ticket(key, {**body.model_dump(), "at": time.time()})
        except KeyError as exc:
            raise HTTPException(404, "falla no registrada") from exc
        return _faults().get(key)

    @app.get("/services/{service}/brief")
    def service_brief(
        service: Annotated[str, Path(pattern=NAME)],
        hours: Annotated[int, Query(ge=1, le=24)] = 1,
    ) -> dict[str, Any]:
        """Un servicio en una respuesta, ya calculado: hallazgos abiertos, endpoints más pesados con su
        anatomía, de quién depende y quién lo llama (grafo de Tempo) y los cambios de 24 h con su tipo."""
        if briefer is None:
            raise HTTPException(503, "brief no configurado")
        return briefer.brief(service, hours)

    @app.get("/anatomy")
    def anatomy(
        service: Annotated[str, Query(pattern=NAME)],
        endpoint: Annotated[str, Query(pattern=NAME)],
    ) -> dict[str, Any]:
        """Dónde se va el tiempo de un endpoint (última muestra de trazas lentas), ayer a esta hora y en el día."""
        if briefer is None:
            raise HTTPException(503, "anatomía no configurada")
        found = briefer.anatomy(service, endpoint)
        if found is None:
            raise HTTPException(404, "sin anatomía para ese endpoint (no está entre los que se muestrean)")
        return found

    @app.get("/sinks")
    def sinks(hours: Annotated[int, Query(ge=1, le=24)] = 2) -> dict[str, Any]:
        """Cuellos que no se ven: llamadas sin trazas (o a una base) que se llevan más de la mitad de los
        pedidos lentos, con los endpoints que afectan."""
        if briefer is None:
            raise HTTPException(503, "anatomía no configurada")
        return briefer.sinks(hours)

    @app.get("/dependencies")
    def dependencies(
        service: Annotated[str, Query(pattern=NAME)],
        hours: Annotated[int, Query(ge=1, le=24)] = 1,
    ) -> dict[str, Any]:
        """Lo que llama el servicio y quién lo llama, con tráfico, error y p95 contra ayer (sin leer trazas)."""
        if briefer is None:
            raise HTTPException(503, "dependencias no configuradas")
        try:
            return briefer.dependencies(service, hours)
        except OSError as exc:
            raise HTTPException(502, f"Prometheus no respondió: {type(exc).__name__}") from exc

    def _red() -> Any:
        if red is None:
            raise HTTPException(503, "RED no configurado")
        if not red.ready():
            raise HTTPException(503, "el detector todavía no corrió (o está apagado en esta copia: POLL_SECONDS=0)")
        return red

    @app.get("/red/services")
    def red_services() -> dict[str, Any]:
        """Tráfico, error y p95 de cada servicio en la última ventana, contra lo habitual y ayer. Sin consultas."""
        return _red().services()

    @app.get("/red/endpoints")
    def red_endpoints(
        service: Annotated[str, Query(pattern=NAME)],
        kind: Literal["server", "client"] = "server",
        sort: Literal["traffic", "errors", "slow"] = "traffic",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict[str, Any]:
        """Endpoints (server) o dependencias (client) de un servicio con su RED, por tráfico, errores o lentitud."""
        return _red().endpoints(service, kind, sort, limit)

    @app.get("/compare")
    def compare(
        service: Annotated[str, Query(pattern=NAME)],
        hours: Annotated[int, Query(ge=1, le=6)] = 1,
        kind: Literal["server", "client"] = "server",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict[str, Any]:
        """Las últimas horas completas contra las mismas de ayer, por endpoint (de la base horaria guardada)."""
        if red is None:
            raise HTTPException(503, "RED no configurado")
        return red.compare(service, hours, kind, limit)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "counts": store.counts(), **(status() if status else {})}

    @app.get("/insights")
    def insights(
        state: Literal["active", "resolved", "all"] = "active",
        service: Service = None,
        hours: Annotated[int, Query(ge=1, le=24 * 30)] = 24,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        importance: Literal["importante", "menor", "all"] = "all",
    ) -> dict[str, Any]:
        """Hallazgos, los importantes primero. `counts`: abiertos por importancia, en total y por servicio."""
        since = time.time() - hours * 3600
        items = store.insights(state=state, service=service, since=since, limit=limit, importance=importance)
        return {"total": len(items), "insights": items, "counts": store.importance_counts()}

    @app.get("/examine")
    def examine(
        service: Annotated[str, Query(pattern=NAME)],
        endpoint: Annotated[str, Query(pattern=NAME)],
        kind: Literal["server", "client"] = "server",
        minutes: Annotated[int, Query(ge=5, le=7 * 24 * 60)] = 60,
        limit: Annotated[int, Query(ge=10, le=300)] = 100,
        route: Annotated[str | None, Query(pattern=ROUTE, max_length=300)] = None,
    ) -> dict[str, Any]:
        """Con qué datos reales se llama al endpoint y cuáles se concentran en las fallas.

        ``route`` (`/x/{id}`): solo las llamadas a esa ruta, para un grupo de la vista resumida.
        """
        if examiner is None:
            raise HTTPException(503, "Tempo no está configurado")
        end = time.time()
        try:
            return examiner(service, endpoint, kind, end - minutes * 60, end, limit, route=route)
        except OSError as exc:
            raise HTTPException(502, f"Tempo no respondió: {type(exc).__name__}") from exc

    @app.get("/context")
    def context(
        service: Annotated[str, Query(pattern=NAME)],
        minutes: Annotated[int, Query(ge=5, le=24 * 60)] = 60,
    ) -> dict[str, Any]:
        """Deploys del servicio y su CPU y memoria de ECS en la ventana, para los gráficos."""
        if contexter is None:
            raise HTTPException(503, "stack-lens no está configurado")
        end = time.time()
        return contexter(service, end - minutes * 60, end)

    @app.get("/deploy-impact")
    def deploy_impact(
        service: Annotated[str, Query(pattern=NAME)],
        at: Annotated[float | None, Query(ge=0)] = None,
        minutes: Annotated[int, Query(ge=10, le=120)] = 30,
    ) -> dict[str, Any]:
        """Antes y después de un deploy (``at`` en epoch; sin ``at``, el último de 24 h): qué endpoints y
        dependencias cambiaron en errores, latencia, 4xx y tráfico, y qué errores aparecieron recién."""
        if impacter is None:
            raise HTTPException(503, "Prometheus no está configurado")
        try:
            return impacter(service, at, minutes)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(502, f"Prometheus no respondió: {type(exc).__name__}") from exc

    @app.get("/accumulation")
    def accumulation(
        cluster: Annotated[str, Query(pattern=CLUSTER)],
        hours: Annotated[int, Query(ge=25, le=7 * 24)] = 48,
    ) -> dict[str, Any]:
        """Servicios del cluster cuyo piso de memoria o CPU sube y no baja hasta que la tarea se reinicia."""
        if accumulator is None:
            raise HTTPException(503, "Prometheus no está configurado")
        try:
            return accumulator(cluster, hours)
        except OSError as exc:
            raise HTTPException(502, f"Prometheus no respondió: {type(exc).__name__}") from exc

    @app.get("/legacy/traffic")
    def legacy_traffic(hours: Annotated[int, Query(ge=1, le=14 * 24)] = 24) -> dict[str, Any]:
        """Llamadas a la EC2 vieja de microservicios (MS_DOMAIN) por puerto y servicio en las últimas
        ``hours``, ya calculadas (una muestra de Tempo cada LEGACY_SECONDS). Para saber qué sigue usando
        cada microservicio que vive ahí y cuándo dejó de usarse."""
        if legacy is None:
            raise HTTPException(503, "la muestra de la EC2 vieja no está configurada (LEGACY_HOSTS)")
        return {"hours": hours, **legacy.traffic(time.time() - hours * 3600)}

    @app.get("/callers")
    def callers(
        address: Annotated[str, Query(pattern=ADDRESS)],
        minutes: Annotated[int, Query(ge=5, le=24 * 60)] = 60,
        limit: Annotated[int, Query(ge=10, le=500)] = 200,
    ) -> dict[str, Any]:
        """Servicios con spans de cliente hacia ``address`` (IP o host): quién lo usa de verdad,
        aunque el destino no esté en su configuración."""
        if caller is None:
            raise HTTPException(503, "Tempo no está configurado")
        end = time.time()
        try:
            return caller(address, end - minutes * 60, end, limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(502, f"Tempo no respondió: {type(exc).__name__}") from exc

    @app.get("/fanout")
    def fanout(
        address: Annotated[list[str], Query(min_length=1, max_length=10)],
        minutes: Annotated[int, Query(ge=5, le=24 * 60)] = 60,
        limit: Annotated[int, Query(ge=10, le=500)] = 300,
    ) -> dict[str, Any]:
        """Por endpoint raíz, cuántas llamadas le hace cada pedido a ``address`` (IP o hosts de un
        mismo cluster, repetido), con qué per_page y qué parte del tiempo del pedido se lleva."""
        if any(not re.fullmatch(ADDRESS, a) for a in address):
            raise HTTPException(422, "dirección inválida: solo IP o nombre de host")
        if fanner is None:
            raise HTTPException(503, "Tempo no está configurado")
        end = time.time()
        try:
            return fanner(address, end - minutes * 60, end, limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(502, f"Tempo no respondió: {type(exc).__name__}") from exc

    @app.get("/entities")
    def entities(
        address: Annotated[list[str], Query(min_length=1, max_length=10)],
        at: Annotated[float | None, Query(ge=0)] = None,
    ) -> dict[str, Any]:
        """Qué hay detrás de cada dirección que llaman los servicios (instancia, MongoDB) y cómo estaba en
        ``at`` (epoch del momento de una traza; sin él, ahora), con el estado de ahora en ``now``. Una que
        falla no tumba a las otras: vuelve con ``error``."""
        if any(not re.fullmatch(ADDRESS, a) for a in address):
            raise HTTPException(422, "dirección inválida: solo IP o nombre de host")
        if at is not None and not (time.time() - ENTITY_MAX_AGE_S <= at <= time.time() + 60):
            raise HTTPException(422, "at fuera de rango: hasta 30 días atrás")
        if describer is None:
            raise HTTPException(503, "stack-lens o el Prometheus de infraestructura no están configurados")

        def one(a: str) -> dict[str, Any]:
            try:
                return describer(a, at)
            except (OSError, ValueError) as exc:
                return {
                    "address": a,
                    "known": False,
                    "kind": "unknown",
                    "status": "unknown",
                    "error": type(exc).__name__,
                }

        with ThreadPoolExecutor(max_workers=5) as pool:
            return {"entities": list(pool.map(one, dict.fromkeys(address)))}

    def _mongo() -> Any:
        if mongo is None:
            raise HTTPException(503, "mongo-analyzer no está configurado")
        return mongo

    def _analyzer_call(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(502, f"mongo-analyzer o Tempo no respondió: {type(exc).__name__}") from exc

    @app.get("/mongo/sources")
    def mongo_sources() -> dict[str, Any]:
        """Las bases que lee mongo-analyzer."""
        svc = _mongo()
        return {"sources": [{"id": s["id"], "name": s["name"]} for s in _analyzer_call(svc.sources)]}

    @app.get("/mongo/slow")
    def mongo_slow(
        source: Annotated[str, Query(pattern=SOURCE)],
        minutes: Annotated[int, Query(ge=5, le=720)] = 60,
        limit: Annotated[int, Query(ge=5, le=50)] = 30,
        traces: bool = False,
    ) -> dict[str, Any]:
        """Las peores consultas de una base (log lento de Mongo), sin los valores de la consulta. Con
        ``traces=true`` suma la traza de cada una (lento: una búsqueda en Tempo por consulta)."""
        svc = _mongo()
        if source not in _analyzer_call(svc.source_ids):
            raise HTTPException(404, "fuente desconocida")
        return _analyzer_call(lambda: svc.slow(source, minutes, limit, traces))

    @app.post("/mongo/spans")
    def mongo_spans(body: Annotated[MongoSpans, Body()]) -> dict[str, Any]:
        """Para los spans de Mongo de una traza, el evento del log lento que les corresponde (si lo hay)."""
        svc = _mongo()
        return _analyzer_call(lambda: svc.for_spans([s.model_dump() for s in body.spans]))

    @app.get("/mongo/traces")
    def mongo_traces(
        ns: Annotated[str, Query(pattern=NAMESPACE)],
        timestamp: Annotated[str, Query(max_length=40)],
        duration_ms: Annotated[float, Query(gt=0, le=3_600_000)],
    ) -> dict[str, Any]:
        """La traza que hizo una consulta del log lento (por colección, hora de fin y duración)."""
        svc = _mongo()
        return _analyzer_call(lambda: svc.traces(ns, timestamp, duration_ms))

    def _stack(path: str, params: dict[str, Any] | None = None) -> Any:
        if stack_get is None:
            raise HTTPException(503, "stack-lens no está configurado")
        try:
            return stack_get(path, params or {})
        except OSError as exc:
            code = getattr(exc, "code", None)
            if code == 404:
                raise HTTPException(404, "el cluster no existe o no tiene instancias EC2") from exc
            raise HTTPException(502, f"stack-lens no respondió: {type(exc).__name__}") from exc

    # Pantalla de Clusters de front-infra: pasa a stack-lens (que calcula todo) por la misma URL de trace-lens
    # que ya está configurada en el front, así no hay que cargar otra. Solo estas tres lecturas.
    @app.get("/clusters")
    def clusters() -> Any:
        """Clusters ECS de la cuenta (stack-lens /ecs/clusters)."""
        return _stack("/ecs/clusters")

    @app.get("/clusters/{cluster}/nodes")
    def cluster_nodes(cluster: Annotated[str, Path(pattern=CLUSTER_NAME)], fresh: bool = False) -> Any:
        """Nodos del cluster con uso real, servicios y avisos (stack-lens /ecs/clusters/{cluster}/nodes)."""
        return _stack(f"/ecs/clusters/{cluster}/nodes", {"fresh": "true"} if fresh else {})

    @app.get("/clusters/{cluster}/nodes/{instance_id}")
    def cluster_node(
        cluster: Annotated[str, Path(pattern=CLUSTER_NAME)],
        instance_id: Annotated[str, Path(pattern=r"^i-[0-9a-f]{8,17}$")],
    ) -> Any:
        """Un nodo con sus tareas (stack-lens /ecs/clusters/{cluster}/nodes/{instance_id})."""
        return _stack(f"/ecs/clusters/{cluster}/nodes/{instance_id}")

    @app.get("/clusters/{cluster}/overview")
    def cluster_overview(cluster: Annotated[str, Path(pattern=CLUSTER_NAME)]) -> Any:
        """Servicios del cluster en la última hora (stack-lens /ecs/clusters/{cluster}/overview)."""
        return _stack(f"/ecs/clusters/{cluster}/overview", {"hours": 1})

    # Asistente de Lazy (front-infra): buscar una variable en todos los servicios (stack-lens muestra el valor
    # solo si es una URL simple) y resolver un host a su balanceador y servicio.
    @app.get("/assistant/env-search")
    def assistant_env_search(
        name: Annotated[str, Query(pattern=r"^[A-Za-z_][A-Za-z0-9_.]{0,63}$")],
        contains: Annotated[str, Query(max_length=100)] = "",
        env: Annotated[str, Query(pattern=r"^(prod|stage|dev)$")] = "prod",
    ) -> Any:
        """Una variable en todos los servicios, Lazy y bucket viejo (stack-lens /env-search)."""
        return _stack("/env-search", {"name": name, "contains": contains, "env": env})

    @app.get("/assistant/domain/{host}")
    def assistant_domain(host: Annotated[str, Path(pattern=r"^[A-Za-z0-9.-]{1,253}$")]) -> Any:
        """Qué hay detrás de un host: balanceador, target group e instancias (stack-lens /domain)."""
        return _stack(f"/domain/{host}")

    @app.get("/mongo/source-for")
    def mongo_source_for(
        service: Annotated[str, Query(pattern=r"^[\w.-]{1,100}$")],
        operation: Annotated[str, Query(pattern=r"^[\w .$:/-]{1,120}$")],
    ) -> dict[str, Any]:
        """La base (fuente del analyzer) a la que van las llamadas de un hallazgo de Mongo."""
        svc = _mongo()
        return _analyzer_call(lambda: svc.source_for(service, operation))

    @app.get("/mongo/origins")
    def mongo_origins(
        key: Annotated[list[str], Query(min_length=1, max_length=MAX_ORIGIN_KEYS)],
    ) -> dict[str, Any]:
        """Qué servicio hizo cada consulta lenta (``key`` = ``ip[:puerto]|base.colección|epoch``): los servicios
        ECS que tenían tareas en esa IP en ese momento, desempatados con los que llaman a esa colección según
        las trazas. Por la VPN, con el puerto, la persona (vpn-lens)."""
        if any(not re.fullmatch(ORIGIN_KEY, k) for k in key):
            raise HTTPException(422, "key inválida: ip[:puerto]|base.colección|epoch")
        if originer is None:
            raise HTTPException(503, "stack-lens o Tempo no están configurados")
        resolve = originer

        def one(k: str) -> dict[str, Any]:
            addr, ns, at = k.split("|")
            ip, _, port = addr.partition(":")
            try:
                return {"key": k, **resolve(ip, ns, float(at), int(port) if port else None)}
            except (OSError, ValueError) as exc:
                return {"key": k, "service": None, "candidates": [], "error": type(exc).__name__}

        # De a dos: cada una puede buscar en Tempo, que con más a la vez empieza a devolver 500.
        with ThreadPoolExecutor(max_workers=2) as pool:
            return {"origins": list(pool.map(one, dict.fromkeys(key)))}

    return app
