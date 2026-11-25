"""SQLite: la anatomía de cada endpoint a lo largo del tiempo (una fila por corrida y endpoint)."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS anatomy (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    at REAL NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS anatomy_key ON anatomy (service, endpoint, at);
CREATE INDEX IF NOT EXISTS anatomy_at ON anatomy (at);
"""


class AnatomyStore:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.execute("PRAGMA journal_mode=WAL")

    def save(self, summary: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO anatomy (service, endpoint, at, data) VALUES (?, ?, ?, ?)",
                (summary["service"], summary["endpoint"], summary["at"], json.dumps(summary)),
            )

    def latest(self, service: str, endpoint: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM anatomy WHERE service=? AND endpoint=? ORDER BY at DESC LIMIT 1",
                (service, endpoint),
            ).fetchone()
        return json.loads(row["data"]) if row else None

    def near(self, service: str, endpoint: str, at: float, tolerance: float) -> dict[str, Any] | None:
        """La corrida más cercana a ``at`` (por ejemplo, ayer a esta hora), si hay una a menos de ``tolerance``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM anatomy WHERE service=? AND endpoint=? AND at BETWEEN ? AND ?"
                " ORDER BY ABS(at - ?) LIMIT 1",
                (service, endpoint, at - tolerance, at + tolerance, at),
            ).fetchone()
        return json.loads(row["data"]) if row else None

    def history(self, service: str, endpoint: str, since: float) -> list[dict[str, Any]]:
        """Cada corrida desde ``since``, resumida: cuándo, p50 de la muestra, la dependencia que más pesa."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM anatomy WHERE service=? AND endpoint=? AND at>=? ORDER BY at",
                (service, endpoint, since),
            ).fetchall()
        out = []
        for r in rows:
            d = json.loads(r["data"])
            top = d["deps"][0] if d.get("deps") else None
            out.append(
                {
                    "at": d["at"],
                    "traces": d["traces"],
                    "ms_p50": d["ms_p50"],
                    "top": top["target"] if top else None,
                    "top_share_pct": top["share_p50_pct"] if top else None,
                }
            )
        return out

    def latest_for_service(self, service: str) -> list[dict[str, Any]]:
        """La última corrida de cada endpoint del servicio."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT a.data FROM anatomy a JOIN (SELECT endpoint, MAX(at) m FROM anatomy WHERE service=?"
                " GROUP BY endpoint) b ON a.endpoint=b.endpoint AND a.at=b.m WHERE a.service=?",
                (service, service),
            ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def latest_all(self, since: float) -> list[dict[str, Any]]:
        """La última corrida de cada endpoint, de las que son posteriores a ``since``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT a.data FROM anatomy a JOIN (SELECT service, endpoint, MAX(at) m FROM anatomy WHERE at>=?"
                " GROUP BY service, endpoint) b ON a.service=b.service AND a.endpoint=b.endpoint AND a.at=b.m",
                (since,),
            ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def prune(self, before: float) -> int:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM anatomy WHERE at < ?", (before,)).rowcount
