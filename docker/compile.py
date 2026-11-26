"""Compila un paquete instalado a módulos nativos (.so) con Cython y borra el código fuente.

Uso (desde site-packages, en la etapa de build de Dockerfile.compiled):
    python compile.py <paquete>

Deja en la carpeta del paquete solo los .so: sin .py, .c ni __pycache__. La imagen final no lleva el
código legible. `annotation_typing=False`: las anotaciones de tipo siguen siendo solo anotaciones (Cython
no las convierte en chequeos de tipo C, que cambiarían el comportamiento).
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from Cython.Build import cythonize
from setuptools import setup

DIRECTIVES = {"language_level": 3, "annotation_typing": False, "binding": True}


def main(package: str) -> None:
    root = Path(package)
    sources = sorted(str(p) for p in root.rglob("*.py"))
    if not sources:
        sys.exit(f"{package}: no hay .py para compilar")
    setup(
        name=f"{package}-compiled",
        ext_modules=cythonize(sources, compiler_directives=DIRECTIVES, nthreads=4, quiet=True),
        script_args=["build_ext", "--inplace", "--parallel", "4"],
    )
    for pattern in ("*.py", "*.c", "*.pyc"):
        for path in root.rglob(pattern):
            path.unlink()
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    shutil.rmtree("build", ignore_errors=True)
    left = [str(p) for p in root.rglob("*") if p.is_file() and p.suffix != ".so"]
    if left:
        sys.exit(f"quedaron archivos que no son .so: {left}")
    print(f"{package}: {len(sources)} módulos compilados")


if __name__ == "__main__":
    main(sys.argv[1])
