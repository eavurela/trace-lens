"""Línea de base de 24 h ya calculada, para no pedirle a Prometheus un día entero cada 2 minutos.

Pedir las 24 h en vivo (sobre todo el p95, que recorre todos los buckets de latencia del día) tarda ~17 s y
se multiplica con cada copia y cada usuario. En cambio, una vez por hora se guardan los conteos de esa hora
por endpoint (llamadas, errores, 4xx y los buckets de latencia) y la base sale de sumar las últimas 24
horas guardadas. El p95 queda igual de exacto que el de Prometheus: se suman los conteos de los buckets y
recién ahí se calcula el percentil, nunca se promedian percentiles.

Al arrancar se completan pocas horas por corrida (de la más nueva hacia atrás) para no cargar Prometheus de
golpe; mientras tanto la base es la de las horas que ya hay.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from trace_lens.engine import ERROR, HTTP_4XX, KINDS

log = logging.getLogger("trace_lens.baseline")

HOUR = 3600
#: Horas que entran en la base (lo que antes era `[24h]` en la consulta).
BASE_HOURS = 24
#: Horas de ayer que también se guardan, para comparar las últimas horas contra ayer a la misma hora.
COMPARE_HOURS = 6
#: Horas guardadas: un poco más que la base, por si el reloj se corre.
KEEP_HOURS = 48
BY = "service, span_name, span_kind"
Key = tuple[str, str, str]
PromQuery = Callable[..., list[dict[str, Any]]]

SCHEMA = """
CREATE TABLE IF NOT EXISTS base_hours (
    hour_end INTEGER NOT NULL,
    service TEXT NOT NULL,
    span_name TEXT NOT NULL,
    span_kind TEXT NOT NULL,
    calls REAL NOT NULL,
    errors REAL NOT NULL,
    http_4xx REAL NOT NULL,
    buckets TEXT NOT NULL,
    PRIMARY KEY (hour_end, service, span_name, span_kind)
);
CREATE TABLE IF NOT EXISTS base_hours_done (hour_end INTEGER PRIMARY KEY);
"""


def hour_queries() -> dict[str, str]:
    """Conteos de una hora por endpoint; se evalúan con `time` = fin de la hora."""
    calls = "traces_spanmetrics_calls_total"
    bucket = "traces_spanmetrics_latency_bucket"
    return {
        "calls": f"sum by ({BY}) (increase({calls}{{{KINDS}}}[1h]))",
        "errors": f"sum by ({BY}) (increase({calls}{{{KINDS}, {ERROR}}}[1h]))",
        "http_4xx": f"sum by ({BY}) (increase({calls}{{{KINDS}, {HTTP_4XX}}}[1h]))",
        "buckets": f"sum by ({BY}, le) (increase({bucket}{{{KINDS}}}[1h]))",
    }


def _le(raw: str) -> float:
    return float("inf") if raw in ("+Inf", "Inf", "inf") else float(raw)


def quantile(q: float, buckets: dict[str, float]) -> float | None:
    """`histogram_quantile` de Prometheus sobre buckets acumulados {le: conteo}."""
    pts = sorted((_le(le), n) for le, n in buckets.items())
    if not pts or pts[-1][0] != float("inf") or pts[-1][1] <= 0:
        return None
    rank = q * pts[-1][1]
    prev_le, prev_n = 0.0, 0.0
    for i, (le, n) in enumerate(pts):
        if n >= rank:
            if le == float("inf"):
                return pts[i - 1][0] if i > 0 else None
            if i == 0 and le <= 0:
                return le
            inside = n - prev_n
            return le if inside <= 0 else prev_le + (le - prev_le) * (rank - prev_n) / inside
        prev_le, prev_n = le, n
    return None


def _key(metric: dict[str, str]) -> Key:
    return (metric.get("service", ""), metric.get("span_name", ""), metric.get("span_kind", "SPAN_KIND_SERVER"))


def _value(sample: dict[str, Any]) -> float:
    try:
        n = float((sample.get("value") or [0, 0])[1])
    except (TypeError, ValueError):
        return 0.0
    return n if n == n and n not in (float("inf"), float("-inf")) else 0.0


def _sample(key: Key, value: float) -> dict[str, Any]:
    service, span_name, span_kind = key
    return {
        "metric": {"service": service, "span_name": span_name, "span_kind": span_kind},
        "value": [0, str(value)],
    }


class Baseline:
    def __init__(self, path: str, query: PromQuery, per_run: int = 3) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._query = query
        self._per_run = per_run
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.execute("PRAGMA journal_mode=WAL")

    @staticmethod
    def _ends(now: float, window_seconds: int) -> list[int]:
        """Fines de las horas de la base, de la más nueva a la más vieja. Como antes (`[24h] offset
        ventana`), la base termina donde empieza la ventana actual."""
        top = int((now - window_seconds) // HOUR * HOUR)
        return [top - i * HOUR for i in range(BASE_HOURS)]

    @staticmethod
    def top_hour(now: float, window_seconds: int) -> int:
        """Fin de la última hora completa antes de la ventana actual."""
        return int((now - window_seconds) // HOUR * HOUR)

    def _wanted(self, now: float, window_seconds: int) -> list[int]:
        """La base y además las horas de ayer que se comparan (``COMPARE_HOURS``), de la más nueva hacia atrás."""
        top = self.top_hour(now, window_seconds)
        return [top - i * HOUR for i in range(BASE_HOURS + COMPARE_HOURS)]

    def done_among(self, ends: list[int]) -> set[int]:
        return self._done() & set(ends)

    def rows(self, service: str, span_kind: str, ends: list[int]) -> list[sqlite3.Row]:
        """Las horas guardadas de un servicio y tipo de span, solo esas horas."""
        if not ends:
            return []
        marks = ",".join("?" * len(ends))
        with self._lock:
            return self._conn.execute(
                f"SELECT * FROM base_hours WHERE service = ? AND span_kind = ? AND hour_end IN ({marks})",  # noqa: S608
                (service, span_kind, *ends),
            ).fetchall()

    def _done(self) -> set[int]:
        with self._lock:
            return {r[0] for r in self._conn.execute("SELECT hour_end FROM base_hours_done")}

    def refresh(self, now: float, window_seconds: int) -> int:
        """Calcula hasta `per_run` horas que falten. Si una falla, sigue la próxima corrida."""
        done = self._done()
        missing = [end for end in self._wanted(now, window_seconds) if end not in done][: self._per_run]
        computed = 0
        for end in missing:
            try:
                self._save(end, self._fetch(end))
            except Exception as exc:  # noqa: BLE001 - un corte de Prometheus no frena la detección
                log.warning("no se pudo calcular la hora %s de la base: %s", end, exc)
                break
            computed += 1
        self._prune(self._ends(now, window_seconds)[0] - KEEP_HOURS * HOUR)
        return computed

    def _fetch(self, end: int) -> dict[Key, dict[str, Any]]:
        rows: dict[Key, dict[str, Any]] = {}

        def row(key: Key) -> dict[str, Any]:
            return rows.setdefault(key, {"calls": 0.0, "errors": 0.0, "http_4xx": 0.0, "buckets": {}})

        q = hour_queries()
        for name in ("calls", "errors", "http_4xx"):
            for s in self._query(q[name], time=end):
                row(_key(s["metric"]))[name] = _value(s)
        for s in self._query(q["buckets"], time=end):
            le = s["metric"].get("le")
            if le is not None:
                row(_key(s["metric"]))["buckets"][le] = _value(s)
        return rows

    def _save(self, end: int, rows: dict[Key, dict[str, Any]]) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM base_hours WHERE hour_end = ?", (end,))
            self._conn.executemany(
                "INSERT INTO base_hours VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (end, *key, r["calls"], r["errors"], r["http_4xx"], json.dumps(r["buckets"]))
                    for key, r in rows.items()
                ],
            )
            self._conn.execute("INSERT OR REPLACE INTO base_hours_done VALUES (?)", (end,))

    def _prune(self, before: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM base_hours WHERE hour_end < ?", (before,))
            self._conn.execute("DELETE FROM base_hours_done WHERE hour_end < ?", (before,))

    def hours(self, now: float, window_seconds: int) -> int:
        """Cuántas de las 24 horas de la base ya están calculadas."""
        return len(set(self._ends(now, window_seconds)) & self._done())

    def results(self, now: float, window_seconds: int) -> dict[str, list[dict[str, Any]]]:
        """La base con la misma forma que las respuestas de Prometheus (`base_calls`, `base_p95`, ...)."""
        ends = self._ends(now, window_seconds)
        with self._lock:
            found = self._conn.execute(
                "SELECT * FROM base_hours WHERE hour_end BETWEEN ? AND ?", (ends[-1], ends[0])
            ).fetchall()
        sums: dict[Key, dict[str, Any]] = {}
        for r in found:
            acc = sums.setdefault(
                (r["service"], r["span_name"], r["span_kind"]),
                {"calls": 0.0, "errors": 0.0, "http_4xx": 0.0, "buckets": {}},
            )
            for name in ("calls", "errors", "http_4xx"):
                acc[name] += r[name]
            for le, n in json.loads(r["buckets"]).items():
                acc["buckets"][le] = acc["buckets"].get(le, 0.0) + n
        names = ("base_calls", "base_errors", "base_http_4xx", "base_p95")
        out: dict[str, list[dict[str, Any]]] = {name: [] for name in names}
        for key, acc in sorted(sums.items()):
            out["base_calls"].append(_sample(key, acc["calls"]))
            if acc["errors"]:
                out["base_errors"].append(_sample(key, acc["errors"]))
            if acc["http_4xx"]:
                out["base_http_4xx"].append(_sample(key, acc["http_4xx"]))
            p95 = quantile(0.95, acc["buckets"])
            if p95 is not None:
                out["base_p95"].append(_sample(key, p95))
        return out
