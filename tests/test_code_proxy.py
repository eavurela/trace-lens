"""/code/source y /code/find: el panel ("Investigar con IA") pide código a code-lens a través de trace-lens,
sin conocer su URL. trace-lens solo valida y reenvía; qué repos puede leer cada investigación lo decide el
panel (los servicios de la traza)."""

from __future__ import annotations

import io
import urllib.error
from typing import Any

from fastapi.testclient import TestClient

from trace_lens.api import create_app
from trace_lens.store import Store


class Code:
    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail = fail

    def __call__(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((path, params))
        if self.fail:
            raise self.fail
        return {"ok": path}


def client(code: Code | None) -> TestClient:
    return TestClient(create_app(Store(":memory:"), code_get=code))


def test_source_reenvia_solo_los_parametros_conocidos() -> None:
    code = Code()
    r = client(code).get(
        "/code/source",
        params={
            "service": "ms-a",
            "path": "src/x.js",
            "line": 69,
            "before": 5,
            "after": 30,
            "commit": "abc1234",
            "otro": "1",
        },
    )
    assert r.status_code == 200 and r.json() == {"ok": "source"}
    assert code.calls == [
        ("source", {"service": "ms-a", "path": "src/x.js", "line": 69, "before": 5, "after": 30, "commit": "abc1234"})
    ]


def test_source_valida_limites() -> None:
    c = client(Code())
    assert c.get("/code/source", params={"service": "ms-a", "path": "x", "after": 500}).status_code == 422
    assert c.get("/code/source", params={"service": "ms-a", "path": "x", "commit": "no sha!"}).status_code == 422
    assert c.get("/code/source", params={"path": "x"}).status_code == 422


def test_find_con_repos() -> None:
    code = Code()
    r = client(code).get("/code/find", params={"term": "getTokenApp", "repo": "uis/orq", "limit": 10})
    assert r.status_code == 200
    assert code.calls == [("find", {"term": "getTokenApp", "repo": "uis/orq", "limit": 10})]


def test_sin_code_lens_503() -> None:
    assert client(None).get("/code/find", params={"term": "x"}).status_code == 503


def test_errores_de_code_lens_se_reenvian_cortos() -> None:
    not_found = urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b'{"detail":"no esta ese archivo"}'))  # type: ignore[arg-type]
    r = client(Code(not_found)).get("/code/source", params={"service": "ms-a", "path": "x"})
    assert r.status_code == 404 and "no esta ese archivo" in r.json()["detail"]
    r = client(Code(TimeoutError())).get("/code/source", params={"service": "ms-a", "path": "x"})
    assert r.status_code == 502


def test_search_y_handler() -> None:
    code = Code()
    c = client(code)
    assert c.get("/code/search", params={"service": "uis-julia", "text": "document-analysis"}).status_code == 200
    handler = c.get("/code/handler", params={"service": "ms-auth", "endpoint": "POST /public-api/person"})
    assert handler.status_code == 200
    assert code.calls == [
        ("search", {"service": "uis-julia", "text": "document-analysis", "limit": 30}),
        ("handler", {"service": "ms-auth", "endpoint": "POST /public-api/person"}),
    ]
    assert c.get("/code/search", params={"service": "x", "text": "ab"}).status_code == 422
