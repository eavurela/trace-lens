"""Nombre del servicio ECS de un servicio de las trazas.

Las trazas usan el ``service.name`` de OTel (``back-nodeapi``) y ECS el nombre del servicio con el
ambiente adelante (``prod-back-nodeapi``), a veces con otra escritura (``front-julia`` →
``prod-front-juliajs``, ``ms-academic-mcp`` → ``prod-ms_academic-mcp``). Se busca en la lista de
servicios ECS de stack-lens: exacto con el prefijo, el nombre tal cual, o el único que empieza así.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable

log = logging.getLogger("trace_lens.ecs_names")


def _norm(name: str) -> str:
    return name.replace("_", "-").lower()


def pick_ecs_service(service: str, names: Iterable[str], env: str = "prod") -> str | None:
    """El servicio ECS de ``service`` en ``names``, o None si no hay uno claro."""
    by_norm = {_norm(n): n for n in names}
    for candidate in (f"{env}-{service}", service):
        if _norm(candidate) in by_norm:
            return by_norm[_norm(candidate)]
    prefix = _norm(f"{env}-{service}")
    starts = [n for key, n in by_norm.items() if key.startswith(prefix)]
    return starts[0] if len(starts) == 1 else None


class EcsNames:
    """``service.name`` → servicio ECS, con la lista de stack-lens en cache; si no se puede saber, el
    nombre tal cual (como antes)."""

    def __init__(
        self,
        load: Callable[[], list[str]],
        env: str = "prod",
        ttl: float = 600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load = load
        self._env = env
        self._ttl = ttl
        self._clock = clock
        self._names: list[str] | None = None
        self._at = 0.0
        self._lock = threading.Lock()

    def _list(self) -> list[str]:
        with self._lock:
            if self._names is not None and self._clock() - self._at < self._ttl:
                return self._names
        names = self._load()
        with self._lock:
            self._names, self._at = names, self._clock()
        return names

    def __call__(self, service: str) -> str:
        try:
            return pick_ecs_service(service, self._list(), self._env) or service
        except OSError as exc:
            log.warning("stack-lens no respondió la lista de servicios ECS: %s", exc)
            return service
