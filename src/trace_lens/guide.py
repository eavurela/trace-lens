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


def _entry_ok(c: Chain) -> bool:
    first = (c.get("steps") or [{}])[0]
    code = first.get("status_code")
    return isinstance(code, int) and code < 400


def _auth_reject(c: Chain) -> bool:
    calls = (c.get("calls") or []) + (c.get("origin_calls") or [])
    return any((x.get("status_code") or 0) in (401, 403) for x in calls)


#: (id, cuándo aplica, texto). El orden es el de lectura.
GUIDE: list[tuple[str, Callable[[Chain], bool], str]] = [
    (
        "efecto",
        _entry_ok,
        "El pedido de entrada (el primer paso) respondió bien: el error no le llegó al usuario. Decilo primero y "
        "después evaluá si igual cuesta algo (rendimiento, datos que quedan mal, ruido en el monitoreo).",
    ),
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
        "historial",
        _has("call_history"),
        "call_history es la misma llamada (quién, a qué destino, con qué método) en otras trazas de la última "
        "media hora, una muestra: si falló siempre y ninguna anduvo, es credencial, configuración, ruta o destino "
        "caído, no el dato de este pedido; si a veces anda, es el dato o el momento.",
    ),
    (
        "caller_entity",
        _has("caller_entity"),
        "caller_entity dice quién hizo el pedido de entrada cuando el que llamó no está trazado (por su IP: una "
        "instancia, otro servicio), con su user agent. Nombralo: es el que hay que corregir si usa mal la ruta.",
    ),
    (
        "credencial",
        _auth_reject,
        "Un 401/403 puede ser esperable. Separá: credencial del usuario (token o sesión vencidos: esperable, no es "
        "un bug salvo que el código lo maneje mal), credencial o clave del servicio (falla siempre: mirá "
        "call_history) o una ruta que exige otra credencial (mirá call_routes).",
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
        "esperable",
        _signal("esperable"),
        "Una señal esperable dice que la falla probablemente es el comportamiento normal (sesión del usuario "
        "vencida, regla de negocio, falta construir o publicar algo), con el porqué. Verificala con lo que veas y, si "
        "cierra, decilo primero: «no hay que arreglar nada en el código» es una respuesta válida y completa. Proponé "
        "cambios solo si el código maneja mal el caso (lo convierte en 5xx, no le avisa al usuario, no vuelve a pedir "
        "el login) y decí que es una mejora, no la causa. No inventes un bug para tener algo que proponer.",
    ),
    (
        "pedido_mal_armado",
        _signal("pedido_mal_armado"),
        "Una señal pedido_mal_armado dice que el 4xx es por la forma del pedido (un campo que falta, un tipo "
        "equivocado), no por una regla de negocio: el bug está en el que llama. Buscá dónde arma ese pedido.",
    ),
    (
        "marcada",
        _signal("marcada"),
        "Una señal marcada es lo que ya decidió una persona sobre esta misma falla en el registro (esperable, ruido "
        "o resuelta que volvió), con su motivo. Tomalo como punto de partida: si la marcaron esperable, confirmá "
        "que sigue siendo lo mismo en vez de buscar un bug; si la marcaron resuelta y volvió, el arreglo no alcanzó "
        "o es otra causa con la misma firma.",
    ),
    (
        "veredicto",
        lambda c: True,
        "Abrí la respuesta con una línea de veredicto, antes de todo: «Veredicto: bug en <servicio>», «Veredicto: "
        "esperable (<por qué>)», «Veredicto: infraestructura (<qué>)» o «Veredicto: no alcanza lo que hay para "
        "saberlo (<qué falta>)». Un 4xx no es un bug por sí solo: primero decidí si es el sistema funcionando bien.",
    ),
    (
        "signals",
        lambda c: True,
        "Las señales (signals) ya resumen estos datos: si una señal y tu lectura de los números no coinciden, "
        "creele a la señal. Las pistas (hint) de los logs y de los errores conocidos son pistas, no veredictos. "
        "Si un valor te parece raro (un tag, un nombre cortado, un código) y no viste el código que lo arma, no lo "
        "declares bug: puede ser una convención; decí que no lo viste.",
    ),
]


def guide_for(chain: Chain) -> list[dict[str, str]]:
    """La guía de los datos que trae esta cadena: [{about, text}]."""
    if not chain.get("found"):
        return []
    return [{"about": key, "text": text} for key, applies, text in GUIDE if applies(chain)]
