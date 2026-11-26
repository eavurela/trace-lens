"""Consultas lentas de Mongo (mongo-analyzer, del log del servidor) cruzadas con las trazas.

El log lento de Mongo dice cuánto revisó cada consulta (docs, plan) pero no qué pedido la hizo; el span
de la instrumentación de Mongo dice qué pedido la hizo pero no cuánto revisó el servidor. Se cruzan por
colección, hora de fin y duración, que en la práctica es único (el log y el span terminan con
milisegundos de diferencia y miden lo mismo).

- Traza → analyzer: para los spans de Mongo lentos, el evento del log que les corresponde.
- Analyzer → traza: para un evento del log, la traza que hizo esa consulta.

Los valores de las consultas no salen de acá: solo la forma (campos y operadores).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any, Protocol

from trace_lens.callers import Searcher, _span_sets

#: Tolerancias del cruce: el log y el span terminan casi juntos y miden casi lo mismo.
END_TOLERANCE_MS = 1500.0
DURATION_TOLERANCE = 0.10
DURATION_TOLERANCE_MIN_MS = 50.0
#: Eventos que se piden al analyzer por colección y ventana.
EVENTS_LIMIT = 50
#: Hasta cuántos spans de una traza se cruzan en un pedido.
MAX_SPANS = 30

_DB = re.compile(r"^[\w-]{1,64}$")
_COLLECTION = re.compile(r"^[\w.-]{1,120}$")
#: Campos del comando que son de la sesión o del cluster, no de la consulta.
_COMMAND_NOISE = frozenset({"lsid", "$clusterTime", "$db", "txnNumber", "$readPreference"})

AnalyzerGet = Callable[[str, dict[str, Any]], Any]


# --- fuentes del analyzer --------------------------------------------------------------------------


def parse_overrides(raw: str) -> dict[str, str]:
    """``instancia=fuente, ...`` para las fuentes cuyo host del log no coincide con la instancia."""
    out: dict[str, str] = {}
    for part in raw.split(","):
        name, _, source = part.strip().partition("=")
        if name.strip() and source.strip():
            out[name.strip()] = source.strip()
    return out


def source_resolver(sources: list[dict[str, Any]], overrides: dict[str, str]) -> Callable[[str], str | None]:
    """Instancia EC2 (``mongo-participation``) → fuente del analyzer, por el host de sus logs
    (``mongo_participation``) o por una excepción."""
    by_host = {
        str((s.get("labels") or {}).get("host", "")).replace("_", "-"): str(s["id"])
        for s in sources
        if s.get("id") and (s.get("labels") or {}).get("host")
    }

    def resolve(instance: str) -> str | None:
        if instance in overrides:
            return overrides[instance]
        if instance in by_host:
            return by_host[instance]
        # mongo-auth-prod → mongo-auth
        return next((sid for host, sid in by_host.items() if instance.startswith(f"{host}-")), None)

    return resolve


# --- eventos ----------------------------------------------------------------------------------------


def mask_command(command: Any, depth: int = 0) -> Any:
    """La forma de la consulta: campos y operadores, valores como ``?``."""
    if isinstance(command, dict):
        if depth == 0:
            command = {k: v for k, v in command.items() if k not in _COMMAND_NOISE}
        out: dict[str, Any] = {}
        for index, (key, value) in enumerate(command.items()):
            # La primera clave nombra la colección ({"find": "participations"}).
            out[key] = value if depth == 0 and index == 0 and isinstance(value, str) else mask_command(value, depth + 1)
        return out
    if isinstance(command, list):
        return [mask_command(item, depth + 1) for item in command[:3]]
    if isinstance(command, bool) or (isinstance(command, int) and -1 <= command <= 1):
        return command
    if isinstance(command, str) and re.fullmatch(r"\$[A-Za-z_][\w.]*", command):
        return command
    return "?"


def _ts_ms(raw: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp() * 1000 if raw else None
    except ValueError:
        return None


def compact_event(e: dict[str, Any]) -> dict[str, Any]:
    """Lo que se muestra de un evento del log lento, sin los valores de la consulta."""
    command = e.get("exampleCommand")
    return {
        "timestamp": e.get("timestamp"),
        "ns": e.get("ns"),
        "durationMs": e.get("durationMillis"),
        "op": next(iter(command), "") if isinstance(command, dict) else "",
        "plan": e.get("planSummary"),
        "queryHash": e.get("queryHash"),
        "severity": e.get("severity"),
        "reasons": [r for r in (e.get("severityReasons") or []) if isinstance(r, str)][:6],
        "docsExamined": e.get("docsExamined"),
        "keysExamined": e.get("keysExamined"),
        "nreturned": e.get("nreturned"),
        "ip": e.get("ip"),
        # ip:puerto de origen: detrás del NAT de la VPN es lo que dice quién era (vpn-lens).
        "remote": e.get("remote"),
        "shape": mask_command(command) if isinstance(command, dict) else None,
    }


def _close(end_a: float, dur_a: float, end_b: float, dur_b: float) -> float | None:
    """Qué tan lejos están dos mediciones (ms), o None si no pueden ser la misma consulta."""
    dt = abs(end_a - end_b)
    dd = abs(dur_a - dur_b)
    if dt > END_TOLERANCE_MS or dd > max(DURATION_TOLERANCE_MIN_MS, DURATION_TOLERANCE * max(dur_a, dur_b)):
        return None
    return dt + dd


def match_spans(spans: list[dict[str, Any]], events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Para cada span (``key``, ``ns``, ``end_ms``, ``duration_ms``), el evento del log que le corresponde."""
    out: dict[str, dict[str, Any]] = {}
    for span in spans:
        best: tuple[float, dict[str, Any]] | None = None
        for e in events:
            end = _ts_ms(e.get("timestamp"))
            if e.get("ns") != span["ns"] or end is None or e.get("durationMillis") is None:
                continue
            gap = _close(span["end_ms"], span["duration_ms"], end, float(e["durationMillis"]))
            if gap is not None and (best is None or gap < best[0]):
                best = (gap, e)
        if best is not None:
            out[span["key"]] = compact_event(best[1])
    return out


def _iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def events_between(analyzer: AnalyzerGet, source: str, ns: str, start_ms: float, end_ms: float) -> list[dict[str, Any]]:
    body = analyzer(
        f"/sources/{source}/worst-events",
        {"time_from": _iso(start_ms), "time_to": _iso(end_ms), "ns": ns, "limit": EVENTS_LIMIT},
    )
    data = body.get("data", body) if isinstance(body, dict) else {}
    return list(data.get("events") or [])


def slow_for_spans(
    spans: list[dict[str, Any]],
    source_of_address: Callable[[str], str | None],
    analyzer: AnalyzerGet,
) -> dict[str, Any]:
    """Para los spans de Mongo de una traza (``key``, ``address``, ``ns``, ``start_ms``, ``end_ms``), el
    evento del log lento que les corresponde. Los que no tienen evento no fueron lentos para el servidor
    (o su base no está en el analyzer)."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    unknown: list[str] = []
    for s in spans[:MAX_SPANS]:
        source = source_of_address(s["address"])
        if source is None:
            unknown.append(s["key"])
            continue
        groups.setdefault((source, s["ns"]), []).append(
            {"key": s["key"], "ns": s["ns"], "end_ms": s["end_ms"], "duration_ms": s["end_ms"] - s["start_ms"]}
        )
    matches: dict[str, Any] = {}
    for (source, ns), items in groups.items():
        start = min(i["end_ms"] - i["duration_ms"] for i in items) - 2000
        end = max(i["end_ms"] for i in items) + 5000
        found = match_spans(items, events_between(analyzer, source, ns, start, end))
        matches.update({k: {**v, "source": source} for k, v in found.items()})
    return {"matches": matches, "without_source": unknown}


def slow_list(analyzer: AnalyzerGet, source: str, minutes: int, limit: int) -> dict[str, Any]:
    """Las peores consultas de una base en los últimos ``minutes``, sin los valores."""
    end = datetime.now(UTC).timestamp() * 1000
    body = analyzer(
        f"/sources/{source}/worst-events",
        {"time_from": _iso(end - minutes * 60_000), "time_to": _iso(end), "limit": limit},
    )
    data = body.get("data", body) if isinstance(body, dict) else {}
    return {"source": source, "minutes": minutes, "events": [compact_event(e) for e in data.get("events") or []]}


# --- analyzer → traza ----------------------------------------------------------------------------------


def trace_query(ns: str, duration_ms: float) -> str:
    """Spans de cliente a esa colección que duraron al menos casi lo mismo (con los dos nombres de atributo)."""
    db, _, collection = ns.partition(".")
    if not _DB.fullmatch(db) or not _COLLECTION.fullmatch(collection):
        raise ValueError("colección inválida: base.colección")
    floor = int(duration_ms * (1 - DURATION_TOLERANCE))
    return (
        f'{{kind=client && (span.db.namespace="{db}" || span.db.name="{db}")'
        f' && (span.db.collection.name="{collection}" || span.db.mongodb.collection="{collection}")'
        f" && duration>={floor}ms}} | select(resource.service.name, span.server.address)"
    )


def trace_candidates(body: dict[str, Any], end_ms: float, duration_ms: float) -> list[dict[str, Any]]:
    """Las trazas cuyo span termina a la misma hora y dura lo mismo que el evento, la más cercana primero."""
    found: list[tuple[float, dict[str, Any]]] = []
    for trace in body.get("traces") or []:
        for span_set in _span_sets(trace):
            for sp in span_set.get("spans") or []:
                start = int(sp.get("startTimeUnixNano") or 0) / 1e6
                dur = int(sp.get("durationNanos") or 0) / 1e6
                gap = _close(start + dur, dur, end_ms, duration_ms)
                if gap is None:
                    continue
                attrs = {a.get("key"): (a.get("value") or {}).get("stringValue") for a in sp.get("attributes") or []}
                found.append(
                    (
                        gap,
                        {
                            "trace_id": str(trace.get("traceID", "")).lower().rjust(32, "0"),
                            "service": attrs.get("service.name") or trace.get("rootServiceName"),
                            "root_service": trace.get("rootServiceName"),
                            "root": trace.get("rootTraceName"),
                            "gap_ms": round(gap),
                        },
                    )
                )
    found.sort(key=lambda f: f[0])
    seen: set[str] = set()
    out = []
    for _, c in found:
        if c["trace_id"] not in seen:
            seen.add(c["trace_id"])
            out.append(c)
    return out[:5]


def find_traces(tempo: Searcher, ns: str, timestamp: str, duration_ms: float) -> dict[str, Any]:
    """La traza que hizo la consulta del log (por colección, hora de fin y duración)."""
    end_ms = _ts_ms(timestamp)
    if end_ms is None:
        raise ValueError("timestamp inválido")
    start_s = (end_ms - duration_ms) / 1000 - 30
    body = tempo.search_body(trace_query(ns, duration_ms), start_s, end_ms / 1000 + 30, 20)
    return {
        "ns": ns,
        "timestamp": timestamp,
        "durationMs": duration_ms,
        "traces": trace_candidates(body, end_ms, duration_ms),
    }


# --- hallazgo → base -------------------------------------------------------------------------------

_SERVICE = re.compile(r"^[\w.-]{1,100}$")
_OPERATION = re.compile(r"^[\w .$:/-]{1,120}$")
#: Donde un span de Mongo nombra al servidor y a la base (convención nueva y vieja).
_PEER = ("server.address", "net.peer.name", "network.peer.address")
_DB_ATTR = ("db.namespace", "db.name")


def source_query(service: str, operation: str) -> str:
    """Spans de Mongo de ``service`` con ese nombre de operación (``aggregate $cmd``), con servidor y base."""
    if not _SERVICE.fullmatch(service) or not _OPERATION.fullmatch(operation):
        raise ValueError("servicio u operación inválidos")
    selected = ", ".join(f"span.{a}" for a in (*_PEER, *_DB_ATTR))
    return (
        # Sin db.system: la instrumentación de Mongo de algunos servicios no lo manda.
        f'{{resource.service.name="{service}" && kind=client && name="{operation}"}}'
        f" | select({selected})"
    )


def common_target(body: dict[str, Any]) -> tuple[str | None, str | None]:
    """El servidor y la base que más aparecen en los spans de la búsqueda."""
    peers: dict[str, int] = {}
    dbs: dict[str, int] = {}
    for trace in body.get("traces") or []:
        for span_set in _span_sets(trace):
            for sp in span_set.get("spans") or []:
                attrs = {a.get("key"): (a.get("value") or {}).get("stringValue") for a in sp.get("attributes") or []}
                peer = next((attrs[k] for k in _PEER if attrs.get(k) and attrs[k] != "nil"), None)
                db = next((attrs[k] for k in _DB_ATTR if attrs.get(k) and attrs[k] != "nil"), None)
                if peer:
                    peers[peer] = peers.get(peer, 0) + 1
                if db:
                    dbs[db] = dbs.get(db, 0) + 1
    top = lambda counts: max(counts, key=counts.__getitem__) if counts else None  # noqa: E731
    return top(peers), top(dbs)


#: Búsquedas en Tempo a la vez al cruzar una lista (cada una mira 30 s alrededor de la consulta: ~1-2 s).
LIST_SEARCHES_IN_PARALLEL = 8


class _Cache(Protocol):
    def get(self, key: str, load: Callable[[], Any]) -> Any:
        """El valor guardado para ``key`` o el que devuelve ``load``."""


def _trace_of(tempo: Searcher, e: dict[str, Any]) -> dict[str, Any] | None:
    found = find_traces(tempo, e["ns"], e["timestamp"], float(e["durationMs"]))["traces"]
    return found[0] if found else None


def attach_traces(tempo: Searcher, events: list[dict[str, Any]], cache: _Cache | None = None) -> list[dict[str, Any]]:
    """Cada consulta lenta con la traza que la hizo (``trace``), o None si Tempo no la tiene: el servicio no
    manda trazas de Mongo (scripts, reportes) o ya pasó su retención. Una búsqueda chica por consulta, en
    paralelo (una sola grande para toda la ventana se corta: Tempo devuelve solo las más recientes)."""

    def one(e: dict[str, Any]) -> dict[str, Any] | None:
        if not (isinstance(e.get("ns"), str) and "." in e["ns"] and e.get("timestamp") and e.get("durationMs")):
            return None
        key = f"mongo:trace:{e['ns']}|{e['timestamp']}|{e['durationMs']}"
        try:
            return cache.get(key, lambda: _trace_of(tempo, e)) if cache else _trace_of(tempo, e)
        except (OSError, ValueError):
            return None

    with ThreadPoolExecutor(max_workers=LIST_SEARCHES_IN_PARALLEL) as pool:
        traces = list(pool.map(one, events))
    return [{**e, "trace": t} for e, t in zip(events, traces, strict=True)]


# --- servicio ------------------------------------------------------------------------------------------


class MongoSlowService:
    """Lo que usa la API: el analyzer, de qué fuente es cada servidor de Mongo (stack-lens) y Tempo."""

    def __init__(
        self,
        analyzer: AnalyzerGet,
        overrides: dict[str, str],
        instance_of: Callable[[str], str | None],
        tempo: Searcher,
        cache: Any,
    ) -> None:
        self._analyzer = analyzer
        self._overrides = overrides
        self._instance_of = instance_of
        self._tempo = tempo
        self._cache = cache

    def sources(self) -> list[dict[str, Any]]:
        def load() -> list[dict[str, Any]]:
            body = self._analyzer("/sources", {})
            items = body if isinstance(body, list) else body.get("sources") or []
            return [{"id": s.get("id"), "name": s.get("name"), "labels": s.get("labels") or {}} for s in items]

        return list(self._cache.get("mongo:sources", load))

    def source_ids(self) -> set[str]:
        return {str(s["id"]) for s in self.sources() if s.get("id")}

    def source_of_address(self, address: str) -> str | None:
        instance = self._cache.get(f"mongo:instance:{address}", lambda: self._instance_of(address))
        return source_resolver(self.sources(), self._overrides)(instance) if instance else None

    def slow(self, source: str, minutes: int, limit: int, traces: bool = False) -> dict[str, Any]:
        """Sin ``traces`` es inmediato; con ``traces`` busca la traza de cada consulta (puede tardar un minuto:
        la pantalla la busca de a una, cuando se la piden)."""
        found = slow_list(self._analyzer, source, minutes, limit)
        if not traces:
            return found
        return {**found, "events": attach_traces(self._tempo, found["events"], self._cache)}

    def for_spans(self, spans: list[dict[str, Any]]) -> dict[str, Any]:
        return slow_for_spans(spans, self.source_of_address, self._analyzer)

    def traces(self, ns: str, timestamp: str, duration_ms: float) -> dict[str, Any]:
        return find_traces(self._tempo, ns, timestamp, duration_ms)

    def source_for(self, service: str, operation: str, minutes: int = 60) -> dict[str, Any]:
        """La fuente del analyzer de las llamadas a Mongo de un hallazgo (servicio + operación): el servidor
        al que van esas llamadas según las trazas; si no se reconoce, la base si se llama como una fuente."""

        def load() -> dict[str, Any]:
            end = datetime.now(UTC).timestamp()
            body = self._tempo.search_body(source_query(service, operation), end - minutes * 60, end, 20)
            address, db = common_target(body)
            source = self.source_of_address(address) if address else None
            if source is None and db in self.source_ids():
                source = db
            return {"service": service, "operation": operation, "address": address, "db": db, "source": source}

        return dict(self._cache.get(f"mongo:source-for:{service}|{operation}", load))
