"""Cómo leer la cadena de una falla, para quien la recibe (el modelo de "Investigar con IA" del panel).

Viaja con la cadena (`guide`): cada dato que trace-lens agrega trae su explicación acá, y solo se mandan las
de los datos que vienen en esa cadena. El panel la pega tal cual; las reglas de alcance, herramientas y formato
quedan en el panel, que es el que controla qué puede hacer el modelo.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

Chain = dict[str, Any]


def _has(key: str) -> Callable[[Chain], bool]:
    return lambda c: bool(c.get(key))


def _any_call(pred: Callable[[dict[str, Any]], bool]) -> Callable[[Chain], bool]:
    return lambda c: any(pred(x) for x in (c.get("calls") or []) + (c.get("origin_calls") or []))


def _signal(*kinds: str) -> Callable[[Chain], bool]:
    return lambda c: any(s.get("kind") in kinds for s in c.get("signals") or [])


#: (id, cuándo aplica, texto). El orden es el de lectura.
GUIDE: list[tuple[str, Callable[[Chain], bool], str]] = [
    (
        "server",
        lambda c: True,
        "Un span de servidor (kind server) de un servicio quiere decir que el pedido llegó a esa aplicación: un 5xx "
        "ahí lo devolvió la aplicación (ella misma o algo que llamó), no el balanceador.",
    ),
    (
        "reached",
        _any_call(lambda x: x.get("reached") is False),
        "En una llamada, reached: false quiere decir que no hay span del servicio llamado: el pedido no llegó a esa "
        "aplicación (respondió el balanceador o la red) o el llamado no está trazado; callee_entity lo aclara.",
    ),
    (
        "origin_calls",
        _has("origin_calls"),
        "origin_calls son las llamadas que hizo el servicio donde nace el error (y las de los saltos siguientes), "
        "aunque hayan andado, con el código que recibió y el endpoint que lo atendió. Si todas respondieron bien, "
        "el error nace en ese servicio después de recibir las respuestas (al procesarlas o armar la suya). Los "
        "servicios llamados están en el alcance: podés leer su código y sus logs para ver qué devuelven.",
    ),
    (
        "callee_entity",
        _any_call(lambda x: bool(x.get("callee_entity") or x.get("db"))),
        "callee_entity dice qué hay detrás de una IP o host sin trazas (por ejemplo una base Mongo) y cómo estaba; "
        "db, qué consulta se hizo. No los llames dependencia sin instrumentar.",
    ),
    (
        "call_routes",
        _has("call_routes"),
        "call_routes compara la llamada que falló con todas las del mismo servicio al mismo destino en esta traza, "
        "por ruta y código. Si esa ruta falla siempre y las otras andan, es esa ruta (permiso, credencial o forma del "
        "pedido), no el destino ni un token vencido; si la misma ruta a veces anda, es el dato o el momento. service "
        "es el nombre del destino en las trazas (puede no ser el del host).",
    ),
    (
        "patterns_reached",
        lambda c: any("calls" in p and "client_calls" not in p for p in c.get("patterns") or []),
        "patterns, cuando el pedido llegó: calls son las llamadas de A a B en la ventana, failed las que fallaron "
        "y failed_pct el porcentaje.",
    ),
    (
        "patterns_unreached",
        lambda c: any("client_calls" in p for p in c.get("patterns") or []),
        "patterns, cuando no llegó: client_calls son TODAS las llamadas de A con ese método en la ventana (a "
        "cualquier destino, no solo las fallidas) y same_code cuántas recibieron ese mismo código; 0 puede ser que "
        "la métrica no lo registre. No los leas como llamadas fallidas.",
    ),
    (
        "pocos_no_es_corte",
        _signal("puntual", "falla_despues", "ruta"),
        "Que falle un porcentaje chico no quiere decir que sea un corte o algo del momento: si el servicio llamado "
        "respondió rápido y con 200, casi siempre es el dato. Antes de proponer reintentos o hablar de cortes, leé "
        "el handler del servicio llamado y fijate qué devuelve con datos así (por ejemplo, sin resultados).",
    ),
    (
        "signals",
        lambda c: True,
        "Las señales (signals) ya resumen estos datos: si una señal y tu lectura de los números no coinciden, "
        "creele a la señal. Las pistas (hint) de los logs y de los errores conocidos son pistas, no veredictos.",
    ),
]


def guide_for(chain: Chain) -> list[dict[str, str]]:
    """La guía de los datos que trae esta cadena: [{about, text}]."""
    if not chain.get("found"):
        return []
    return [{"about": key, "text": text} for key, applies, text in GUIDE if applies(chain)]
