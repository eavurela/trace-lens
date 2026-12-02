"""Firma de una falla: dos trazas con la misma falla dan la misma firma (aunque cambien ids, montos o el usuario),
y fallas distintas dan firmas distintas. El panel la usa para no investigar dos veces lo mismo."""

from __future__ import annotations

from trace_lens.signature import normalize, signature_of


def _chain(target="/api/participation-teacher/totals?mainEntityId=253646", msg="", code=502, callee="back-owner"):
    return {
        "found": True,
        "origin_span": "s3",
        "steps": [
            {
                "span_id": "s1",
                "service": "front-owner",
                "kind": "server",
                "name": "GET /api/:entity/:id",
                "error": True,
            },
            {
                "span_id": "s3",
                "service": "back-owner",
                "kind": "server",
                "name": "GET /api/:entity/:id",
                "route": "/api/:entity/:id",
                "error": True,
                "status_code": code,
                "message": msg,
            },
        ],
        "calls": [
            {
                "caller": "front-owner",
                "callee": callee,
                "method": "GET",
                "target": target,
                "status_code": code,
                "error": True,
            }
        ],
        "origin_calls": [],
    }


def test_misma_falla_con_otros_datos_da_la_misma_firma() -> None:
    a = signature_of(_chain(msg="Cast to ObjectId failed for value 64fa1b2c3d4e5f6a7b8c9d0e at path _id"))
    b = signature_of(
        _chain(
            target="/api/participation-teacher/totals?mainEntityId=900984",
            msg="Cast to ObjectId failed for value 11aa22bb33cc44dd55ee66ff at path _id",
        )
    )
    assert a["key"] == b["key"] and len(a["key"]) == 16
    assert "back-owner" in a["text"] and "502" in a["text"]


def test_otra_falla_da_otra_firma() -> None:
    base = signature_of(_chain())
    assert signature_of(_chain(code=500))["key"] != base["key"]
    assert signature_of(_chain(callee="ms-otro"))["key"] != base["key"]
    assert signature_of(_chain(target="/api/participation-teacher/students"))["key"] != base["key"]


def test_normaliza_numeros_ids_y_valores() -> None:
    assert normalize('User 12345 "ana" not found in 64fa1b2c3d4e5f6a7b8c9d0e') == 'user # "…" not found in #'
    assert normalize("timeout of 3000ms exceeded") == "timeout of #ms exceeded"


def test_sin_cadena_no_hay_firma() -> None:
    assert signature_of({"found": False}) is None
