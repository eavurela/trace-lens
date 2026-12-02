"""Registro de fallas: una fila por firma (ver signature.py).

Cuándo apareció por primera y última vez, en cuántas trazas, qué servicios toca, su riesgo, su estado (lo cambia
una persona desde el panel: abierta, esperable, ruido, resuelta) y las investigaciones de IA que se hicieron.
Una falla resuelta que vuelve a aparecer se reabre sola; una esperable o ruido, no.

Es la base de la pantalla Fallas y, más adelante, del ticket de Jira: cada fila ya tiene el problema, el
contexto, cuántas veces pasa y el riesgo de dejarla. Las investigaciones se archivan además en S3 (archived).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from typing import Any

STATUSES = ("abierta", "esperable", "ruido", "resuelta")
SAMPLE_TRACES = 5
#: Rutas donde una falla deja datos mal o le pega a la plata: suben el riesgo.
_SENSITIVE = re.compile(r"pay|pago|cart|debt|deuda|refund|invoice|factur|enroll|inscrip|delete|remove|borr", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS faults (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    parts TEXT NOT NULL,
    services TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    seen INTEGER NOT NULL,
    sample_traces TEXT NOT NULL,
    risk TEXT NOT NULL,
    history TEXT,
    status TEXT NOT NULL DEFAULT 'abierta',
    status_by TEXT,
    status_at REAL,
    status_note TEXT
);
CREATE TABLE IF NOT EXISTS fault_analyses (
    investigation_id TEXT PRIMARY KEY,
    key TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    model TEXT,
    cost_usd REAL,
    answer TEXT NOT NULL,
    created_at REAL NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS fault_analyses_key ON fault_analyses(key);
"""


def risk_of(chain: dict[str, Any]) -> dict[str, Any]:
    """Riesgo de dejar la falla, con sus motivos: si le llega al usuario, cuánto pasa y si toca plata o datos."""
    reasons: list[str] = []
    score = 0
    entry = ((chain.get("steps") or [{}])[0]).get("status_code")
    if isinstance(entry, int) and entry >= 500:
        score += 2
        reasons.append(f"le llega al usuario: el pedido de entrada respondió {entry}")
    elif isinstance(entry, int) and entry >= 400:
        score += 1
        reasons.append(f"el pedido de entrada respondió {entry}")
    else:
        reasons.append("no le llegó al usuario: el pedido de entrada respondió bien")
    h = chain.get("call_history") or {}
    failed, ok = int(h.get("failed") or 0), int(h.get("ok") or 0)
    if failed + ok:
        share = failed / (failed + ok)
        if share >= 0.2 and failed >= 5:
            score += 2
            reasons.append(f"frecuente: falló {failed} de {failed + ok} en {h.get('window_min', 30)} min")
        elif failed >= 3:
            score += 1
            reasons.append(f"se repite: {failed} fallas en {h.get('window_min', 30)} min")
    targets = " ".join(str(c.get("target", "")) for c in chain.get("calls") or [])
    if _SENSITIVE.search(targets) or any(_SENSITIVE.search(s) for s in chain.get("services") or []):
        score += 1
        reasons.append("toca pagos o datos (cobros, deudas, inscripciones, borrados)")
    level = "alta" if score >= 3 else "media" if score >= 2 else "baja"
    return {"level": level, "score": score, "reasons": reasons}


class FaultStore:
    def __init__(self, path: str) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    def observe(self, chain: dict[str, Any]) -> None:
        """Suma la traza a su falla (una vez por traza); la crea si es nueva y reabre una resuelta."""
        sig = chain.get("signature") or {}
        key, at, trace = sig.get("key"), float(chain.get("at") or time.time()), chain.get("trace_id") or ""
        if not key:
            return
        risk = json.dumps(risk_of(chain), ensure_ascii=False)
        history = json.dumps(chain.get("call_history") or {}, ensure_ascii=False)
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM faults WHERE key = ?", (key,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO faults (key, text, parts, services, first_seen, last_seen, seen, sample_traces, risk,"
                    " history) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (
                        key,
                        sig.get("text", ""),
                        json.dumps(sig.get("parts") or {}, ensure_ascii=False),
                        json.dumps(chain.get("services") or []),
                        at,
                        at,
                        json.dumps([trace] if trace else []),
                        risk,
                        history,
                    ),
                )
                return
            samples = json.loads(row["sample_traces"])
            if trace and trace in samples:
                return
            samples = ([trace] + samples)[:SAMPLE_TRACES] if trace else samples
            status, note = row["status"], row["status_note"]
            if status == "resuelta" and at > (row["status_at"] or 0):
                status, note = "abierta", f"volvió a aparecer después de marcarla resuelta ({row['status_by']})"
            self._conn.execute(
                "UPDATE faults SET last_seen = MAX(last_seen, ?), first_seen = MIN(first_seen, ?), seen = seen + 1,"
                " sample_traces = ?, risk = ?, history = ?, status = ?, status_note = ? WHERE key = ?",
                (at, at, json.dumps(samples), risk, history, status, note, key),
            )

    def set_status(self, key: str, status: str, *, by: str, note: str = "", at: float | None = None) -> None:
        if status not in STATUSES:
            raise ValueError(f"estado inválido: {status}")
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE faults SET status = ?, status_by = ?, status_at = ?, status_note = ? WHERE key = ?",
                (status, by[:120], at or time.time(), note[:500], key),
            )
            if cur.rowcount == 0:
                raise KeyError(key)

    def add_analysis(
        self,
        key: str,
        *,
        investigation_id: str,
        trace_id: str,
        model: str,
        cost_usd: float,
        answer: str,
        created_at: float,
    ) -> None:
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM faults WHERE key = ?", (key,)).fetchone() is None:
                raise KeyError(key)
            self._conn.execute(
                "INSERT OR REPLACE INTO fault_analyses (investigation_id, key, trace_id, model, cost_usd, answer,"
                " created_at, archived) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (investigation_id, key, trace_id, model, cost_usd, answer, created_at),
            )

    def mark_archived(self, investigation_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE fault_analyses SET archived = 1 WHERE investigation_id = ?", (investigation_id,))

    def pending_archive(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT a.*, f.services, f.text FROM fault_analyses a JOIN faults f USING (key)"
                " WHERE a.archived = 0 ORDER BY a.created_at LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "key": row["key"],
            "text": row["text"],
            "parts": json.loads(row["parts"]),
            "services": json.loads(row["services"]),
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
            "seen": row["seen"],
            "sample_traces": json.loads(row["sample_traces"]),
            "risk": json.loads(row["risk"]),
            "history": json.loads(row["history"] or "{}"),
            "status": row["status"],
            "status_by": row["status_by"],
            "status_at": row["status_at"],
            "status_note": row["status_note"],
        }

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM faults WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            analyses = self._conn.execute(
                "SELECT investigation_id, trace_id, model, cost_usd, answer, created_at, archived"
                " FROM fault_analyses WHERE key = ? ORDER BY created_at DESC",
                (key,),
            ).fetchall()
        out = self._row(row)
        out["analyses"] = [{**dict(a), "archived": bool(a["archived"])} for a in analyses]
        return out

    def list(self, service: str | None = None, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where, args = [], []
        if status:
            where.append("f.status = ?")
            args.append(status)
        if service:
            where.append("EXISTS (SELECT 1 FROM json_each(f.services) WHERE value = ?)")
            args.append(service)
        sql = (
            "SELECT f.*, (SELECT COUNT(*) FROM fault_analyses a WHERE a.key = f.key) AS analyses_count FROM faults f"
            + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY f.last_seen DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, (*args, limit)).fetchall()
        return [{**self._row(r), "analyses_count": r["analyses_count"]} for r in rows]
