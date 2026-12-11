"""Configuración por variables de entorno."""

from __future__ import annotations

import os
from dataclasses import dataclass

from trace_lens.detect import Thresholds
from trace_lens.importance import Rules


@dataclass(frozen=True)
class Settings:
    prometheus_url: str
    tempo_url: str
    #: Host para Tempo detrás de un ALB que enruta por nombre (si se le pega por IP).
    tempo_host_header: str = ""
    stack_lens_url: str = ""
    #: Prometheus con los exporters de máquinas y bases (node_exporter, mongodb_exporter).
    infra_prometheus_url: str = ""
    #: mongo-analyzer (log lento de Mongo) y las fuentes cuyo host del log no es el nombre de la instancia.
    mongo_analyzer_url: str = ""
    mongo_source_overrides: str = ""
    #: IPs con las que llega a la VPC lo que entra por la VPN (NAT): en Mongo lento se informan como VPN.
    vpn_nat_ips: str = "10.0.11.95"
    #: vpn-lens: quién estaba detrás de una conexión que salió por el NAT de la VPN (ip:puerto + momento).
    vpn_lens_url: str = ""
    #: code-lens: el código de los servicios (handler, líneas de un frame) para la cadena de una falla.
    code_lens_url: str = ""
    #: lazy-loki para los logs alrededor de una traza (Investigar con IA); tenant de los servicios.
    loki_url: str = ""
    loki_tenant: str = "utnba"
    #: Archivo del registro de fallas en S3 (bucket de reportes de agentreviewer); vacío = sin archivo.
    faults_bucket: str = ""
    archive_seconds: int = 300
    aws_region: str = "us-east-1"
    lazy_url: str = ""
    lazy_token: str = ""
    db_path: str = "/data/trace-lens.db"
    tz: str = "America/Argentina/Buenos_Aires"
    poll_seconds: int = 120
    window_seconds: int = 600
    #: Cuánto hacia atrás se busca el inicio de un cambio.
    lookback_seconds: int = 3 * 3600
    #: Cada cuánto se vuelven a buscar causas y deploys de un hallazgo abierto.
    reexplain_seconds: int = 900
    #: Trazas con error que se leen para encontrar las causas.
    sample_traces: int = 10
    #: Trazas por muestra (las que fallan y las que andan) para ver en qué dato se concentran las fallas.
    examine_traces: int = 50
    #: Un hallazgo se cierra si no aparece durante este tiempo.
    resolve_after_seconds: int = 300
    retention_days: int = 30
    #: Anatomía de endpoints: cada cuánto (0 = apagada), cuántos endpoints y cuántas trazas por endpoint.
    anatomy_seconds: int = 900
    anatomy_endpoints: int = 20
    anatomy_sample: int = 8
    anatomy_retention_days: int = 7
    #: EC2 vieja de microservicios (MS_DOMAIN): hosts cuyo tráfico se mide por puerto para la migración a
    #: Lazy, cada cuánto (0 = apagado) y cuántos días se guarda.
    legacy_hosts: str = ""
    legacy_seconds: int = 300
    legacy_retention_days: int = 14
    #: Guardas de Tempo (tempo_guard.py): consultas a la vez, cuánto se espera un lugar y timeouts.
    tempo_max_concurrent: int = 4
    tempo_wait_seconds: float = 20
    tempo_search_timeout_seconds: float = 30
    tempo_trace_timeout_seconds: float = 20
    thresholds: Thresholds = Thresholds()
    #: Qué hallazgo es importante (arriba en el front) y cuál menor (ver importance.py).
    importance: Rules = Rules()


def settings_from_env() -> Settings:
    def env(name: str, default: str = "") -> str:
        return os.getenv(name, default).strip()

    prometheus = env("PROMETHEUS_URL")
    tempo = env("TEMPO_URL")
    if not prometheus or not tempo:
        raise SystemExit("PROMETHEUS_URL y TEMPO_URL son obligatorias")
    return Settings(
        prometheus_url=prometheus.rstrip("/"),
        tempo_url=tempo.rstrip("/"),
        tempo_host_header=env("TEMPO_HOST_HEADER"),
        stack_lens_url=env("STACK_LENS_URL").rstrip("/"),
        infra_prometheus_url=env("INFRA_PROMETHEUS_URL").rstrip("/"),
        mongo_analyzer_url=env("MONGO_ANALYZER_URL").rstrip("/"),
        mongo_source_overrides=env("MONGO_SOURCE_OVERRIDES"),
        vpn_nat_ips=env("VPN_NAT_IPS", "10.0.11.95"),
        vpn_lens_url=env("VPN_LENS_URL").rstrip("/"),
        code_lens_url=env("CODE_LENS_URL").rstrip("/"),
        loki_url=env("LOKI_URL").rstrip("/"),
        loki_tenant=env("LOKI_TENANT", "utnba"),
        faults_bucket=env("FAULTS_BUCKET"),
        archive_seconds=int(env("ARCHIVE_SECONDS", "300")),
        aws_region=env("AWS_REGION", env("AWS_DEFAULT_REGION", "us-east-1")),
        lazy_url=env("LAZY_URL").rstrip("/"),
        lazy_token=env("LAZY_TOKEN"),
        db_path=env("TRACE_LENS_DB", "/data/trace-lens.db"),
        tz=env("TZ_NAME", "America/Argentina/Buenos_Aires"),
        poll_seconds=int(env("POLL_SECONDS", "120")),
        window_seconds=int(env("WINDOW_SECONDS", "600")),
        anatomy_seconds=int(env("ANATOMY_SECONDS", "900")),
        anatomy_endpoints=int(env("ANATOMY_ENDPOINTS", "20")),
        anatomy_sample=int(env("ANATOMY_SAMPLE", "8")),
        legacy_hosts=env("LEGACY_HOSTS"),
        legacy_seconds=int(env("LEGACY_SECONDS", "300")),
        tempo_max_concurrent=int(env("TEMPO_MAX_CONCURRENT", "4")),
        tempo_wait_seconds=float(env("TEMPO_WAIT_SECONDS", "20")),
        tempo_search_timeout_seconds=float(env("TEMPO_SEARCH_TIMEOUT_SECONDS", "30")),
        tempo_trace_timeout_seconds=float(env("TEMPO_TRACE_TIMEOUT_SECONDS", "20")),
    )
