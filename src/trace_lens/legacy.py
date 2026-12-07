"""Tráfico hacia la EC2 vieja de microservicios (MS_DOMAIN): quién la sigue llamando y a qué puerto.

Sirve a la migración de esos microservicios a Lazy: cada puerto es un microservicio, y uno se puede
apagar en la EC2 cuando nadie lo llama hace un tiempo. Cada ``LEGACY_SECONDS`` se busca en Tempo una
muestra de los spans de cliente hacia esos hosts de la ventana que pasó y se guarda por servicio y
puerto (llamadas y trazas). ``traffic`` lo junta para las últimas horas, sin tocar Tempo.

Es una muestra: a la EC2 van ~400 trazas por minuto y la búsqueda corta en ``limit``, así que un
puerto con poco tráfico puede no aparecer en una ventana (queda ``truncated``). Sirve para ver quién
llama y el reparto; "sin llamadas" se lee junto con las ventanas que cubre. El conteo exacto sale de
las métricas TraceQL de Tempo (procesador local-blocks) cuando estén aplicadas.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Protocol

from trace_lens.callers import _ADDRESS, PEER_ATTRIBUTES

PORT_ATTRIBUTES = ("server.port", "net.peer.port")

SCHEMA = """
CREATE TABLE IF NOT EXISTS legacy_calls (
    at REAL NOT NULL,
    service TEXT NOT NULL,
    port INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    traces INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS legacy_calls_at ON legacy_calls (at);
CREATE TABLE IF NOT EXISTS legacy_runs (
    at REAL PRIMARY KEY,
    window_seconds INTEGER NOT NULL,
    traces INTEGER NOT NULL,
    truncated INTEGER NOT NULL
);
"""


class Searcher(Protocol):
    def search_body(self, query: str, start: float, end: float, limit: int, spss: int = 5) -> dict[str, Any]:
        """La respuesta de búsqueda de Tempo con los atributos de ``select``."""


def legacy_query(hosts: list[str]) -> str:
    """TraceQL de los spans de cliente hacia cualquiera de ``hosts``, con servicio y puerto."""
    if not hosts:
        raise ValueError("sin hosts")
    for host in hosts:
        if not _ADDRESS.fullmatch(host):
            raise ValueError("dirección inválida: solo IP o nombre de host")
    match = " || ".join(f'span.{attr}="{host}"' for host in hosts for attr in PEER_ATTRIBUTES)
    ports = ", ".join(f"span.{a}" for a in PORT_ATTRIBUTES)
    return f"{{kind=client && ({match})}} | select(resource.service.name, {ports})"


def _attrs(span: dict[str, Any]) -> dict[str, str]:
    out = {}
    for attr in span.get("attributes") or []:
        value = attr.get("value") or {}
        raw = value.get("stringValue", value.get("intValue"))
        if raw is not None:
            out[attr.get("key", "")] = str(raw)
    return out


def _port(attrs: dict[str, str]) -> int | None:
    for key in PORT_ATTRIBUTES:
        if attrs.get(key, "").isdigit():
            return int(attrs[key])
    return None


def summarize(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Llamadas y trazas por (servicio, puerto). Tempo devuelve hasta ``spss`` spans por traza y el total en
    ``matched``: el total se reparte entre los puertos en la proporción de los spans que vinieron."""
    calls: dict[tuple[str, int], float] = defaultdict(float)
    traces: dict[tuple[str, int], int] = defaultdict(int)
    for trace in body.get("traces") or []:
        seen: set[tuple[str, int]] = set()
        for span_set in [s for s in (trace.get("spanSets") or [trace.get("spanSet")]) if s]:
            spans = span_set.get("spans") or []
            keys = []
            for span in spans:
                attrs = _attrs(span)
                service, port = attrs.get("service.name"), _port(attrs)
                if service and port is not None:
                    keys.append((service, port))
            if not keys:
                continue
            total = max(int(span_set.get("matched") or 0), len(keys))
            for key in keys:
                calls[key] += total / len(keys)
            seen |= set(keys)
        for key in seen:
            traces[key] += 1
    return [
        {"service": s, "port": p, "calls": round(calls[(s, p)]), "traces": traces[(s, p)]} for (s, p) in sorted(calls)
    ]


class LegacyStore:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    def save(self, at: float, window: int, rows: list[dict[str, Any]], traces: int, truncated: bool) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO legacy_calls (at, service, port, calls, traces) VALUES (?, ?, ?, ?, ?)",
                [(at, r["service"], r["port"], r["calls"], r["traces"]) for r in rows],
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO legacy_runs (at, window_seconds, traces, truncated) VALUES (?, ?, ?, ?)",
                (at, window, traces, int(truncated)),
            )

    def prune(self, before: float) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM legacy_calls WHERE at < ?", (before,))
            self._conn.execute("DELETE FROM legacy_runs WHERE at < ?", (before,))

    def traffic(self, since: float) -> dict[str, Any]:
        """Por puerto: quién llamó, cuánto (en la muestra) y cuándo fue la última vez; y qué cubre la muestra."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT port, service, SUM(calls) AS calls, SUM(traces) AS traces, MAX(at) AS last_seen"
                " FROM legacy_calls WHERE at >= ? GROUP BY port, service ORDER BY port, calls DESC",
                (since,),
            ).fetchall()
            runs = self._conn.execute(
                "SELECT COUNT(*) AS n, SUM(truncated) AS cut, MIN(at) AS first, MAX(at) AS last"
                " FROM legacy_runs WHERE at >= ?",
                (since,),
            ).fetchone()
        ports: dict[int, dict[str, Any]] = {}
        for r in rows:
            item = ports.setdefault(r["port"], {"port": r["port"], "calls": 0, "last_seen": 0.0, "callers": []})
            item["calls"] += r["calls"]
            item["last_seen"] = max(item["last_seen"], r["last_seen"])
            item["callers"].append(
                {"service": r["service"], "calls": r["calls"], "traces": r["traces"], "last_seen": r["last_seen"]}
            )
        return {
            "since": since,
            "runs": runs["n"] or 0,
            "truncated_runs": runs["cut"] or 0,
            "first_run": runs["first"],
            "last_run": runs["last"],
            "ports": [ports[p] for p in sorted(ports)],
        }


class LegacyJob:
    """Una corrida: la muestra de la ventana que pasó, guardada por servicio y puerto."""

    def __init__(self, store: LegacyStore, tempo: Searcher, hosts: list[str], limit: int = 1000, spss: int = 20):
        self._store, self._tempo, self._query = store, tempo, legacy_query(hosts)
        self._limit, self._spss = limit, spss

    def run(self, window: int, now: float | None = None) -> dict[str, Any]:
        end = now if now is not None else time.time()
        body = self._tempo.search_body(self._query, end - window, end, self._limit, spss=self._spss)
        rows = summarize(body)
        found = len(body.get("traces") or [])
        truncated = found >= self._limit
        self._store.save(end, window, rows, found, truncated)
        return {"traces": found, "truncated": truncated, "pairs": len(rows)}


__all__ = ["PEER_ATTRIBUTES", "LegacyJob", "LegacyStore", "legacy_query", "summarize"]
