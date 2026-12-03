"""Archivo del registro de fallas en S3: que los análisis no se pierdan con el disco de la instancia."""

from __future__ import annotations

import json

import pytest

from trace_lens.archive import FaultArchive, fault_prefix, service_of
from trace_lens.faults import FaultStore

KEY = "7536d9e828998e01"


class FakeBucket:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False

    def put(self, key: str, body: bytes, content_type: str) -> None:
        if self.fail:
            raise PermissionError("AccessDenied")
        self.objects[key] = body

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def list(self, prefix: str, delimiter: str = "") -> tuple[list[str], list[str]]:
        keys = [k for k in self.objects if k.startswith(prefix)]
        if not delimiter:
            return sorted(keys), []
        prefixes = sorted(
            {prefix + k[len(prefix) :].split(delimiter)[0] + delimiter for k in keys if delimiter in k[len(prefix) :]}
        )
        return sorted(k for k in keys if delimiter not in k[len(prefix) :]), prefixes


def _chain(trace="a" * 32, at=1_796_000_000.0):
    return {
        "found": True,
        "trace_id": trace,
        "at": at,
        "services": ["front-owner", "back-owner"],
        "signature": {
            "key": KEY,
            "text": "back-owner /api/:entity/:id · 502",
            "parts": {"origin": "back-owner /api/:entity/:id"},
        },
        "steps": [{"service": "front-owner", "status_code": 502}],
        "calls": [],
        "signals": [],
    }


def _store(tmp_path, name="f.db"):
    s = FaultStore(str(tmp_path / name))
    s.observe(_chain())
    s.add_analysis(
        KEY,
        investigation_id="inv1",
        trace_id="a" * 32,
        model="Claude Sonnet 5.5",
        cost_usd=0.07,
        answer="### Dónde explota\nback-owner",
        created_at=1_796_000_100.0,
    )
    return s


def test_carpeta_por_servicio_donde_nace() -> None:
    f = {"key": KEY, "parts": {"origin": "back-owner /api/:entity/:id"}, "services": ["front-owner"]}
    assert service_of(f) == "back-owner"
    assert fault_prefix(f) == f"pipeline-reports/back-owner/faults/{KEY}/"
    assert service_of({"key": KEY, "parts": {}, "services": ["Front Julia"]}) == "front-julia"
    assert service_of({"key": KEY}) == "sin-servicio"


def test_sube_lo_pendiente_una_sola_vez(tmp_path) -> None:
    store, bucket = _store(tmp_path), FakeBucket()
    arch = FaultArchive(store, bucket)
    assert arch.run_once() == {"analyses": 1, "faults": 1, "errors": 0}
    base = f"pipeline-reports/back-owner/faults/{KEY}/"
    assert set(bucket.objects) == {f"{base}2026-11-30-inv1.json", f"{base}2026-11-30-inv1.md", f"{base}fault.json"}
    assert "Dónde explota" in bucket.objects[f"{base}2026-11-30-inv1.md"].decode()
    assert arch.run_once() == {"analyses": 0, "faults": 0, "errors": 0}, "nada nuevo: no vuelve a subir"
    # Un cambio de estado se archiva con su historia.
    store.set_status(KEY, "esperable", by="ana", note="token vencido", at=1_796_000_200.0)
    assert arch.run_once()["faults"] == 1
    snap = json.loads(bucket.objects[f"{base}fault.json"])
    assert snap["status"] == "esperable" and snap["status_log"][-1]["by"] == "ana"
    assert snap["analyses"][0]["investigation_id"] == "inv1" and "answer" not in snap["analyses"][0]


def test_sin_permiso_queda_pendiente(tmp_path) -> None:
    store, bucket = _store(tmp_path), FakeBucket()
    bucket.fail = True
    arch = FaultArchive(store, bucket)
    assert arch.run_once()["errors"] >= 1 and "AccessDenied" in arch.state["last_error"]
    assert len(store.pending_archive()) == 1 and store.pending_faults() == [KEY]
    bucket.fail = False
    assert arch.run_once() == {"analyses": 1, "faults": 1, "errors": 0}
    assert arch.state["last_error"] is None


def test_restaura_en_una_base_vacia(tmp_path) -> None:
    store, bucket = _store(tmp_path), FakeBucket()
    store.set_status(KEY, "ruido", by="ana", note="bot", at=1_796_000_200.0)
    FaultArchive(store, bucket).run_once()

    fresh = FaultStore(str(tmp_path / "nueva.db"))
    got = FaultArchive(fresh, bucket).restore()
    assert got == {"faults": 1, "analyses": 1, "skipped": 0}
    f = fresh.get(KEY)
    assert f["status"] == "ruido" and f["status_by"] == "ana" and f["seen"] == 1
    assert f["analyses"][0]["answer"].startswith("### Dónde explota") and f["analyses"][0]["archived"] is True
    assert fresh.status_log(KEY)[-1]["note"] == "bot"
    assert fresh.pending_faults() == [] and fresh.pending_archive() == [], "lo restaurado no se vuelve a subir"
    # Correrlo de nuevo no duplica ni pisa.
    assert FaultArchive(fresh, bucket).restore() == {"faults": 0, "analyses": 0, "skipped": 1}


def test_base_vieja_suma_columnas(tmp_path) -> None:
    import sqlite3

    path = str(tmp_path / "vieja.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE faults (key TEXT PRIMARY KEY, text TEXT NOT NULL, parts TEXT NOT NULL, services TEXT NOT NULL,"
        " first_seen REAL NOT NULL, last_seen REAL NOT NULL, seen INTEGER NOT NULL, sample_traces TEXT NOT NULL,"
        " risk TEXT NOT NULL, history TEXT, status TEXT NOT NULL DEFAULT 'abierta', status_by TEXT, status_at REAL,"
        " status_note TEXT);"
    )
    conn.close()
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO faults VALUES ('0000000000000001', 't', '{}', '[]', 1.0, 2.0, 1, '[]', '{}', '{}', 'abierta',"
        " NULL, NULL, NULL)"
    )
    conn.commit()
    conn.close()
    store = FaultStore(path)
    store.observe(_chain())
    assert sorted(store.pending_faults()) == ["0000000000000001", KEY], "las viejas también se archivan"


def test_api_del_archivo(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from trace_lens.api import create_app
    from trace_lens.store import Store

    store, bucket = _store(tmp_path), FakeBucket()
    client = TestClient(create_app(Store(":memory:"), faults=store, archive=FaultArchive(store, bucket)))
    st = client.get("/faults/archive").json()
    assert st["enabled"] and st["pending_analyses"] == 1 and st["pending_faults"] == 1
    assert client.post("/faults/archive/run").json()["analyses"] == 1
    assert client.get("/faults/archive").json()["pending_analyses"] == 0
    assert client.post("/faults/restore").json()["skipped"] == 1
    off = TestClient(create_app(Store(":memory:"), faults=store))
    assert off.get("/faults/archive").json()["enabled"] is False
    assert off.post("/faults/restore").status_code == 503


@pytest.mark.parametrize("bad", ["", "x"])
def test_restore_ignora_basura(tmp_path, bad) -> None:
    bucket = FakeBucket()
    bucket.objects["pipeline-reports/back-owner/review/r1.json"] = b"{}"
    store = FaultStore(str(tmp_path / f"f{bad}.db"))
    assert FaultArchive(store, bucket).restore() == {"faults": 0, "analyses": 0, "skipped": 0}
