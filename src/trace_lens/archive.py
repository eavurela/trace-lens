"""Archivo del registro de fallas en S3: que los análisis no dependan del disco de la instancia.

En el bucket de los reportes de agentreviewer (codebuild_source_bucket), bajo un prefijo propio:

    pipeline-reports/{servicio}/faults/{firma}/fault.json          la falla, su estado y la historia de estados
    pipeline-reports/{servicio}/faults/{firma}/{fecha}-{id}.json   cada investigación de IA (y .md legible)

{servicio} es donde nace la falla. Se sube lo pendiente cada pocos minutos; si S3 no responde o falta el
permiso, queda pendiente en la base y se reintenta. `restore` reconstruye el registro desde S3 (base vacía o
perdida). Solo escribe, lee y lista ese prefijo: el rol no puede borrar.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Protocol

log = logging.getLogger("trace_lens.archive")

ROOT = "pipeline-reports/"
_SAFE = re.compile(r"[^a-z0-9._-]+")


class Bucket(Protocol):
    def put(self, key: str, body: bytes, content_type: str) -> None: ...
    def get(self, key: str) -> bytes: ...
    def list(self, prefix: str, delimiter: str = "") -> tuple[list[str], list[str]]: ...


def service_of(fault: dict[str, Any]) -> str:
    """Servicio donde nace la falla (para la carpeta), seguro para una clave de S3."""
    origin = str((fault.get("parts") or {}).get("origin") or "").split(" ")[0]
    name = origin or next(iter(fault.get("services") or []), "")
    return _SAFE.sub("-", name.lower()).strip("-") or "sin-servicio"


def fault_prefix(fault: dict[str, Any]) -> str:
    return f"{ROOT}{service_of(fault)}/faults/{fault['key']}/"


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def analysis_markdown(fault: dict[str, Any], a: dict[str, Any]) -> str:
    risk = fault.get("risk") or {}
    lines = [
        f"# {fault.get('text', '')}",
        "",
        f"- Firma: `{fault['key']}` · servicios: {', '.join(fault.get('services') or [])}",
        f"- Investigación: {a['investigation_id']} · {_day(a['created_at'])} · {a.get('model') or 'IA'}"
        f" · traza `{a['trace_id']}` · US$ {a.get('cost_usd') or 0}",
        f"- Riesgo {risk.get('level', '?')}: {'; '.join(risk.get('reasons') or [])}",
        f"- Estado: {fault.get('status')}"
        + (f" ({fault['status_by']}: {fault['status_note']})" if fault.get("status_by") else ""),
        "",
        a.get("answer") or "",
    ]
    return "\n".join(lines) + "\n"


class FaultArchive:
    def __init__(self, store: Any, bucket: Bucket) -> None:
        self._store = store
        self._bucket = bucket
        self.state: dict[str, Any] = {"last_run": None, "last_error": None, "uploaded": 0}

    def _put_json(self, key: str, data: Any) -> None:
        self._bucket.put(key, json.dumps(data, ensure_ascii=False, indent=1).encode(), "application/json")

    def run_once(self) -> dict[str, int]:
        """Sube las investigaciones y fallas pendientes. Lo que falla queda pendiente para la próxima."""
        done = {"analyses": 0, "faults": 0, "errors": 0}
        for a in self._store.pending_archive(limit=50):
            fault = self._store.get(a["key"])
            if fault is None:
                continue
            base = f"{fault_prefix(fault)}{_day(a['created_at'])}-{a['investigation_id']}"
            record = {
                k: a[k] for k in ("investigation_id", "key", "trace_id", "model", "cost_usd", "answer", "created_at")
            }
            try:
                self._put_json(f"{base}.json", record)
                self._bucket.put(f"{base}.md", analysis_markdown(fault, a).encode(), "text/markdown; charset=utf-8")
            except Exception as exc:  # noqa: BLE001 - queda pendiente
                done["errors"] += 1
                self.state["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                break
            self._store.mark_archived(a["investigation_id"])
            done["analyses"] += 1
        for key in self._store.pending_faults(limit=50):
            fault = self._store.get(key)
            if fault is None:
                continue
            started = time.time()
            snapshot = {k: v for k, v in fault.items() if k != "analyses"}
            snapshot["status_log"] = self._store.status_log(key)
            snapshot["analyses"] = [
                {k: a[k] for k in ("investigation_id", "trace_id", "model", "created_at")} for a in fault["analyses"]
            ]
            try:
                self._put_json(f"{fault_prefix(fault)}fault.json", snapshot)
            except Exception as exc:  # noqa: BLE001
                done["errors"] += 1
                self.state["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                break
            self._store.mark_fault_archived(key, started)
            done["faults"] += 1
        if not done["errors"] and (done["analyses"] or done["faults"]):
            self.state["last_error"] = None
        self.state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.state["uploaded"] += done["analyses"] + done["faults"]
        return done

    def restore(self) -> dict[str, int]:
        """Carga desde S3 las fallas e investigaciones que no estén en la base (no pisa nada)."""
        out = {"faults": 0, "analyses": 0, "skipped": 0}
        _, services = self._bucket.list(ROOT, "/")
        for svc_prefix in services:
            keys, _ = self._bucket.list(f"{svc_prefix}faults/")
            faults = [k for k in keys if k.endswith("/fault.json")]
            for k in faults:
                fault = json.loads(self._bucket.get(k))
                if self._store.restore(fault):
                    out["faults"] += 1
                else:
                    out["skipped"] += 1
            have = {a for k in faults for a in self._analysis_ids(k)}
            for k in keys:
                if not k.endswith(".json") or k.endswith("/fault.json"):
                    continue
                inv_id = k.rsplit("/", 1)[1][len("YYYY-MM-DD-") : -len(".json")]
                if inv_id in have:
                    continue
                a = json.loads(self._bucket.get(k))
                try:
                    self._store.add_analysis(
                        a["key"],
                        investigation_id=a["investigation_id"],
                        trace_id=a["trace_id"],
                        model=a.get("model") or "",
                        cost_usd=a.get("cost_usd") or 0,
                        answer=a.get("answer") or "",
                        created_at=a["created_at"],
                        archived=True,
                    )
                    out["analyses"] += 1
                except KeyError:
                    out["skipped"] += 1
        return out

    def _analysis_ids(self, fault_key: str) -> set[str]:
        """Investigaciones que ya están en la base local para esa falla (no se vuelven a cargar)."""
        key = fault_key.rsplit("/", 2)[-2]
        fault = self._store.get(key)
        return {a["investigation_id"] for a in (fault or {}).get("analyses") or []}

    def loop(self, seconds: int) -> None:
        while True:
            try:
                done = self.run_once()
                if done["analyses"] or done["faults"]:
                    log.info("archivo de fallas: %s", done)
            except Exception:  # noqa: BLE001 - el loop no muere
                log.exception("archivo de fallas")
            time.sleep(seconds)


class S3Bucket:
    """Bucket real (boto3, credenciales de la cadena por defecto: el rol de la instancia)."""

    def __init__(self, name: str, region: str = "us-east-1") -> None:
        import boto3  # solo si hay bucket configurado

        self._name = name
        self._s3 = boto3.client("s3", region_name=region)

    def put(self, key: str, body: bytes, content_type: str) -> None:
        self._s3.put_object(Bucket=self._name, Key=key, Body=body, ContentType=content_type)

    def get(self, key: str) -> bytes:
        return self._s3.get_object(Bucket=self._name, Key=key)["Body"].read()

    def list(self, prefix: str, delimiter: str = "") -> tuple[list[str], list[str]]:
        keys: list[str] = []
        prefixes: list[str] = []
        kwargs: dict[str, Any] = {"Bucket": self._name, "Prefix": prefix}
        if delimiter:
            kwargs["Delimiter"] = delimiter
        for page in self._s3.get_paginator("list_objects_v2").paginate(**kwargs):
            keys += [o["Key"] for o in page.get("Contents") or []]
            prefixes += [p["Prefix"] for p in page.get("CommonPrefixes") or []]
        return keys, prefixes
