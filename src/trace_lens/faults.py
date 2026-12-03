"""Registro de fallas: una fila por firma (ver signature.py).

Cuándo apareció por primera y última vez, en cuántas trazas, qué servicios toca, su riesgo, su estado (lo cambia
una persona desde el panel: abierta, esperable, ruido, resuelta) y las investigaciones de IA que se hicieron.
Una falla resuelta que vuelve a aparecer se reabre sola; una esperable o ruido, no.

Es la base de la pantalla Fallas y, más adelante, del ticket de Jira: cada fila ya tiene el problema, el
contexto, cuántas veces pasa y el riesgo de dejarla. Todo se archiva además en S3 (archive.py): las
investigaciones (archived) y la falla con su historia de estados (changed_at / archived_at).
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
CREATE TABLE IF NOT EXISTS fault_status_log (
    key TEXT NOT NULL,
    status TEXT NOT NULL,
    by TEXT,
    at REAL NOT NULL,
    note TEXT,
    PRIMARY KEY (key, at)
);
"""
#: Columnas sumadas después (bases ya creadas): cuándo cambió algo que vale archivar y cuándo se archivó.
_ADDED = (
    ("faults", "changed_at", "REAL"),
    ("faults", "archived_at", "REAL"),
    # Lo que la falla necesita para un ticket: señales, deploys, repo y commit de cada servicio (context_of).
    ("faults", "context", "TEXT"),
    # El ticket de Jira que se creó para esta falla (uno por firma).
    ("faults", "ticket", "TEXT"),
)


def context_of(chain: dict[str, Any]) -> dict[str, Any]:
    """Lo de la cadena que un ticket necesita y que no está en la firma: chico, sin datos del pedido."""
    code: dict[str, Any] = {}
    for c in chain.get("code") or []:
        r = c.get("result") or {}
        commit = r.get("commit") or {}
        if c.get("service") and r.get("repo") and c["service"] not in code:
            code[c["service"]] = {"repo": r["repo"], "commit": commit.get("sha"), "commit_date": commit.get("date")}
    deploys = {
        svc: {k: d.get(k) for k in ("kind", "status", "minutes_before", "reason")}
        for svc, d in (chain.get("deploys") or {}).items()
        if isinstance(d, dict)
    }
    first = (chain.get("steps") or [{}])[0]
    return {
        "entry": {k: first.get(k) for k in ("service", "name", "status_code")},
        "signals": [{"kind": s.get("kind"), "text": s.get("text")} for s in chain.get("signals") or []][:12],
        "deploys": deploys,
        "code": code,
    }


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
    expected = [s for s in chain.get("signals") or [] if s.get("kind") == "esperable"]
    if expected:
        # Lo normal no es riesgo: queda abajo de la lista aunque pase seguido.
        level = "baja"
        reasons.append(f"probablemente esperable ({', '.join(s.get('rule', '') for s in expected)})")
    return {"level": level, "score": score, "reasons": reasons}


def marked_signal(status: dict[str, Any] | None) -> dict[str, str] | None:
    """Lo que ya decidió una persona sobre esta falla, como señal para la IA (None si sigue abierta sin más)."""
    if not status:
        return None
    by, note = status.get("status_by") or "alguien", status.get("status_note") or ""
    when = time.strftime("%Y-%m-%d", time.localtime(status["status_at"])) if status.get("status_at") else "antes"
    why = f": «{note[:300]}»" if note else " (sin motivo escrito)"
    if status.get("status") in ("esperable", "ruido"):
        return {
            "kind": "marcada",
            "text": f"En el registro de fallas, {by} marcó esta misma falla como {status['status']} el {when}{why}.",
        }
    if status.get("status") == "abierta" and note.startswith("volvió a aparecer"):
        return {
            "kind": "marcada",
            "text": f"Esta falla se había marcado resuelta y volvió a aparecer ({note}): el arreglo no alcanzó o hay "
            "otra causa con la misma firma.",
        }
    return None


class FaultStore:
    def __init__(self, path: str) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)
            for table, column, kind in _ADDED:
                have = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if column not in have:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            # Fallas de antes del archivo (o de una versión que no las marcaba): que se archiven una vez.
            self._conn.execute("UPDATE faults SET changed_at = last_seen WHERE changed_at IS NULL")

    def observe(self, chain: dict[str, Any]) -> None:
        """Suma la traza a su falla (una vez por traza); la crea si es nueva y reabre una resuelta."""
        sig = chain.get("signature") or {}
        key, at, trace = sig.get("key"), float(chain.get("at") or time.time()), chain.get("trace_id") or ""
        if not key:
            return
        risk = json.dumps(risk_of(chain), ensure_ascii=False)
        history = json.dumps(chain.get("call_history") or {}, ensure_ascii=False)
        context = json.dumps(context_of(chain), ensure_ascii=False)
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM faults WHERE key = ?", (key,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO faults (key, text, parts, services, first_seen, last_seen, seen, sample_traces, risk,"
                    " history, changed_at, context) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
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
                        time.time(),
                        context,
                    ),
                )
                return
            samples = json.loads(row["sample_traces"])
            if trace and trace in samples:
                return
            samples = ([trace] + samples)[:SAMPLE_TRACES] if trace else samples
            status, note, changed = row["status"], row["status_note"], row["changed_at"]
            if status == "resuelta" and at > (row["status_at"] or 0):
                status, note = "abierta", f"volvió a aparecer después de marcarla resuelta ({row['status_by']})"
                changed = time.time()
                self._log_status(key, status, "trace-lens", changed, note)
            self._conn.execute(
                "UPDATE faults SET last_seen = MAX(last_seen, ?), first_seen = MIN(first_seen, ?), seen = seen + 1,"
                " sample_traces = ?, risk = ?, history = ?, status = ?, status_note = ?, changed_at = ?, context = ?"
                " WHERE key = ?",
                (at, at, json.dumps(samples), risk, history, status, note, changed, context, key),
            )

    def set_ticket(self, key: str, ticket: dict[str, Any]) -> None:
        """Guarda el ticket de Jira creado para la falla (key, url, proyecto, quién y cuándo)."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE faults SET ticket = ?, changed_at = ? WHERE key = ?",
                (json.dumps(ticket, ensure_ascii=False), time.time(), key),
            )
            if cur.rowcount == 0:
                raise KeyError(key)

    def _log_status(self, key: str, status: str, by: str, at: float, note: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO fault_status_log (key, status, by, at, note) VALUES (?, ?, ?, ?, ?)",
            (key, status, by, at, note),
        )

    def set_status(self, key: str, status: str, *, by: str, note: str = "", at: float | None = None) -> None:
        if status not in STATUSES:
            raise ValueError(f"estado inválido: {status}")
        when = at or time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE faults SET status = ?, status_by = ?, status_at = ?, status_note = ?, changed_at = ?"
                " WHERE key = ?",
                (status, by[:120], when, note[:500], time.time(), key),
            )
            if cur.rowcount == 0:
                raise KeyError(key)
            self._log_status(key, status, by[:120], when, note[:500])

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
        archived: bool = False,
    ) -> None:
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM faults WHERE key = ?", (key,)).fetchone() is None:
                raise KeyError(key)
            self._conn.execute(
                "INSERT OR REPLACE INTO fault_analyses (investigation_id, key, trace_id, model, cost_usd, answer,"
                " created_at, archived) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (investigation_id, key, trace_id, model, cost_usd, answer, created_at, int(archived)),
            )
            if not archived:
                self._conn.execute("UPDATE faults SET changed_at = ? WHERE key = ?", (time.time(), key))

    def status(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, status_by, status_at, status_note FROM faults WHERE key = ?", (key,)
            ).fetchone()
        return dict(row) if row else None

    def pending_faults(self, limit: int = 50) -> list[str]:
        """Fallas con algo nuevo que archivar (creada, cambio de estado o investigación nueva)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key FROM faults WHERE changed_at IS NOT NULL"
                " AND (archived_at IS NULL OR archived_at < changed_at) ORDER BY changed_at LIMIT ?",
                (limit,),
            ).fetchall()
        return [r["key"] for r in rows]

    def mark_fault_archived(self, key: str, at: float) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE faults SET archived_at = ? WHERE key = ?", (at, key))

    def status_log(self, key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, by, at, note FROM fault_status_log WHERE key = ? ORDER BY at", (key,)
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM faults").fetchone()[0])

    def restore(self, fault: dict[str, Any]) -> bool:
        """Vuelve a cargar una falla archivada si no está. Sus investigaciones van aparte (add_analysis)."""
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM faults WHERE key = ?", (fault["key"],)).fetchone():
                return False
            now = time.time()
            self._conn.execute(
                "INSERT INTO faults (key, text, parts, services, first_seen, last_seen, seen, sample_traces, risk,"
                " history, status, status_by, status_at, status_note, changed_at, archived_at, context, ticket)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fault["key"],
                    fault.get("text", ""),
                    json.dumps(fault.get("parts") or {}, ensure_ascii=False),
                    json.dumps(fault.get("services") or []),
                    fault.get("first_seen") or now,
                    fault.get("last_seen") or now,
                    int(fault.get("seen") or 1),
                    json.dumps(fault.get("sample_traces") or []),
                    json.dumps(fault.get("risk") or {}, ensure_ascii=False),
                    json.dumps(fault.get("history") or {}, ensure_ascii=False),
                    fault.get("status") if fault.get("status") in STATUSES else "abierta",
                    fault.get("status_by"),
                    fault.get("status_at"),
                    fault.get("status_note"),
                    now,
                    now,
                    json.dumps(fault.get("context") or {}, ensure_ascii=False),
                    json.dumps(fault["ticket"], ensure_ascii=False) if fault.get("ticket") else None,
                ),
            )
            for e in fault.get("status_log") or []:
                self._log_status(fault["key"], e["status"], e.get("by") or "", e["at"], e.get("note") or "")
        return True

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
            "context": json.loads(row["context"] or "{}"),
            "ticket": json.loads(row["ticket"]) if row["ticket"] else None,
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
