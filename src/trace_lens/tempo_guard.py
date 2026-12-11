"""Guardas de las consultas a Tempo: una consulta grande lo tira (502), así que todas pasan por acá.

- Concurrencia máxima: un semáforo global; si no hay lugar en ``wait_s``, ``TempoBusy`` (un ``OSError``,
  así las rutas responden 502 como con cualquier corte de Tempo) en vez de apilar consultas.
- Topes de ``limit``, ``spss`` (Tempo no acepta más de 100) y de la ventana de búsqueda: se recortan.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


class TempoBusy(OSError):
    """Tempo ya tiene todas las consultas que se le permiten."""


class TempoGuard:
    def __init__(
        self,
        max_concurrent: int = 4,
        wait_s: float = 20.0,
        max_limit: int = 1000,
        max_spss: int = 100,
        max_window_s: int = 7 * 24 * 3600,
    ) -> None:
        self._sem = threading.BoundedSemaphore(max(1, max_concurrent))
        self._wait = wait_s
        self._max_limit = max_limit
        self._max_spss = max_spss
        self._max_window = max_window_s
        self._lock = threading.Lock()
        self._in_flight = 0
        self._rejected = 0

    def clamp_search(self, start: float, end: float, limit: int, spss: int) -> tuple[float, float, int, int]:
        """La búsqueda dentro de los topes: la ventana se corta hacia atrás desde ``end``."""
        start = max(start, end - self._max_window)
        return start, end, min(max(1, limit), self._max_limit), min(max(1, spss), self._max_spss)

    @contextmanager
    def slot(self) -> Iterator[None]:
        if not self._sem.acquire(timeout=self._wait):
            with self._lock:
                self._rejected += 1
            raise TempoBusy(f"Tempo ocupado: ya hay {self.stats()['in_flight']} consultas en curso")
        with self._lock:
            self._in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1
            self._sem.release()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"in_flight": self._in_flight, "rejected": self._rejected}
