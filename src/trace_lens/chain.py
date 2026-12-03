"""La cadena de una falla en una traza: dónde explota, por dónde vino y qué señales hay. Sin I/O.

Es la base del análisis para desarrollo ("Investigar con IA"): no alcanza con mostrar el código del span
que falla, hay que seguir la falla hasta donde se originó. Acá se arma, a partir de la traza entera:

- el **camino**: de la raíz al span elegido y, desde ahí, hacia abajo por los hijos con error hasta donde
  nace. Solo los pasos que dicen algo (servidores, llamadas, spans con error o excepción);
- las **llamadas** entre servicios del camino, con su código HTTP y si el pedido llegó a la aplicación
  (si el servicio llamado no tiene span, respondió el balanceador);
- las **excepciones** con sus frames de código propio (sin `node_modules` ni internos), listos para pedirle
  a code-lens esas líneas;
- **señales** que separan causas antes de leer código: respuesta HTML parseada como JSON, `Promise.all`
  que tira abajo todo el pedido, pedido que no llegó, etc.

Lo que no se ve en una sola traza (qué % de las llamadas falla, si arrancó con un deploy) lo suma
`chain_service`.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from dataclasses import asdict, dataclass, field
from typing import Any

from trace_lens.examine import mask, masked_path, templatize

#: Pasos como máximo en el camino (una traza puede tener miles de spans).
MAX_STEPS = 16
#: Frames de código propio por excepción.
MAX_FRAMES = 6
MAX_TEXT = 400

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}")
_JWT_ANY = re.compile(r"eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}")
#: Prefijos del contenedor que no son parte del repo.
_APP_PREFIXES = re.compile(r"^(?:file://)?(?:/home/node/app|/usr/src/app|/opt/app|/srv/app|/workspace|/app)/")
_JS_FRAME = re.compile(r"^\s*at (?:async )?(?:(?P<fn>.+?) \()?(?P<file>[^()\s]+?):(?P<line>\d+)(?::\d+)?\)?\s*$")
_PY_FRAME = re.compile(r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+)(?:, in (?P<fn>\S+))?')
_GO_FRAME = re.compile(r"^\s*(?P<file>/\S+\.go):(?P<line>\d+)")
_JAVA_FRAME = re.compile(r"^\s*at (?P<fn>[\w.$<>]+)\((?P<file>[\w$]+\.(?:java|kt)):(?P<line>\d+)\)")
_VENDOR = re.compile(r"node_modules/|^node:|^internal/|site-packages/|/usr/lib/|/usr/local/lib/|/go/pkg/mod/")
_INTERNAL_HOST = re.compile(r"^(?P<svc>[a-z0-9][a-z0-9_-]*)\.(?:(?:prod|stage|dev)\.)?internal-utn\.org$")


@dataclass(frozen=True)
class Frame:
    path: str
    line: int
    function: str = ""


@dataclass(frozen=True)
class Exc:
    type: str
    message: str
    frames: tuple[Frame, ...] = ()
    #: Funciones de la pila que no son código propio pero explican algo (Promise.all, retries).
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Span:
    span_id: str
    parent_id: str | None
    service: str
    name: str
    kind: str
    error: bool
    message: str
    start: float
    end: float
    attrs: dict[str, str] = field(default_factory=dict)
    exceptions: tuple[Exc, ...] = ()

    @property
    def duration_ms(self) -> float:
        return round((self.end - self.start) * 1000, 1)


# --- leer la traza ---------------------------------------------------------------------------------


def _hex(b64: str | None) -> str | None:
    if not b64:
        return None
    try:
        return base64.b64decode(b64).hex()
    except (ValueError, TypeError):
        return b64.lower()


def _value(v: dict[str, Any]) -> str:
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in v:
            return str(v[key])
    return ""


def _attrs(items: list[dict[str, Any]] | None) -> dict[str, str]:
    return {a.get("key", ""): _value(a.get("value") or {}) for a in items or []}


def scrub(text: str, limit: int = MAX_TEXT) -> str:
    """Mails, tokens y JWT fuera; el texto, recortado."""
    text = _EMAIL.sub("•••@•••", text or "")
    text = _BEARER.sub(lambda m: f"{m.group(1)} •••", text)
    text = _JWT_ANY.sub("•••", text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def repo_path(raw: str) -> str | None:
    """`file:///home/node/app/src/util/index.js` → `src/util/index.js`; None si no es código propio."""
    path = raw.strip()
    if _VENDOR.search(path):
        return None
    path = _APP_PREFIXES.sub("", path)
    if path.startswith("file://"):
        path = path[len("file://") :]
    if path.startswith("/"):
        idx = path.find("/src/")
        if idx < 0:
            return None
        path = path[idx + 1 :]
    return path or None


def parse_stack(stack: str) -> tuple[tuple[Frame, ...], tuple[str, ...]]:
    """Frames de código propio (JS, Python, Go, Java) y notas de la pila (`Promise.all`)."""
    frames: list[Frame] = []
    notes: list[str] = []
    for line in (stack or "").splitlines():
        if "Promise.all" in line and "Promise.all" not in notes:
            notes.append("Promise.all")
        if "Promise.allSettled" in line and "Promise.allSettled" not in notes:
            notes.append("Promise.allSettled")
        m = _JS_FRAME.match(line) or _PY_FRAME.match(line) or _GO_FRAME.match(line) or _JAVA_FRAME.match(line)
        if not m:
            continue
        path = repo_path(m.group("file"))
        if not path:
            continue
        fn = (m.groupdict().get("fn") or "").replace("async ", "").strip()
        frame = Frame(path=path, line=int(m.group("line")), function=fn)
        if frame not in frames:
            frames.append(frame)
        if len(frames) >= MAX_FRAMES:
            break
    return tuple(frames), tuple(notes)


def parse_spans(body: dict[str, Any]) -> list[Span]:
    trace = body.get("trace", body) if isinstance(body, dict) else {}
    out: list[Span] = []
    for rs in trace.get("resourceSpans") or trace.get("batches") or []:
        service = _attrs((rs.get("resource") or {}).get("attributes")).get("service.name") or "desconocido"
        for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
            for s in ss.get("spans") or []:
                status = s.get("status") or {}
                excs: list[Exc] = []
                for ev in s.get("events") or []:
                    if ev.get("name") != "exception":
                        continue
                    ea = _attrs(ev.get("attributes"))
                    frames, notes = parse_stack(ea.get("exception.stacktrace", ""))
                    excs.append(
                        Exc(
                            type=ea.get("exception.type", ""),
                            message=scrub(ea.get("exception.message", "")),
                            frames=frames,
                            notes=notes,
                        )
                    )
                out.append(
                    Span(
                        span_id=_hex(s.get("spanId")) or "",
                        parent_id=_hex(s.get("parentSpanId")),
                        service=service,
                        name=s.get("name") or "",
                        kind=(s.get("kind") or "").replace("SPAN_KIND_", "").lower() or "internal",
                        error=status.get("code") == "STATUS_CODE_ERROR",
                        message=scrub(status.get("message") or ""),
                        start=int(s.get("startTimeUnixNano") or 0) / 1e9,
                        end=int(s.get("endTimeUnixNano") or 0) / 1e9,
                        attrs=_attrs(s.get("attributes")),
                        exceptions=tuple(excs),
                    )
                )
    return out


# --- el camino -------------------------------------------------------------------------------------


def host_service(host: str) -> str:
    """`back-nodeapi.prod.internal-utn.org` → `back-nodeapi`; cualquier otro host queda igual."""
    m = _INTERNAL_HOST.match((host or "").lower())
    return m.group("svc") if m else host


def _client_host(a: dict[str, str]) -> str:
    full = a.get("url.full") or a.get("http.url") or ""
    return a.get("server.address") or a.get("net.peer.name") or urllib.parse.urlsplit(full).hostname or ""


def learned_hosts(spans: list[Span], children: dict[str, list[Span]]) -> dict[str, str]:
    """Host → servicio que lo atiende, según las llamadas de la traza que llegaron a un servicio instrumentado.

    `ms-back-partners.prod…` lo atiende `back-partners`: el nombre del host no alcanza. Con esto, las llamadas
    que no llegaron (un 401 antes del middleware) se nombran con el servicio, no con el host."""
    out: dict[str, str] = {}
    for s in spans:
        if s.kind != "client":
            continue
        host = _client_host(s.attrs).lower()
        callee = next((c for c in children.get(s.span_id, []) if c.kind == "server" and c.service != s.service), None)
        if host and callee is not None and host not in out:
            out[host] = callee.service
    return out


def callee_of(host: str, hosts: dict[str, str] | None = None) -> str:
    return (hosts or {}).get((host or "").lower()) or host_service(host)


def _status_code(a: dict[str, str]) -> int | None:
    raw = a.get("http.response.status_code") or a.get("http.status_code")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def client_address(a: dict[str, str]) -> str:
    """IP de quien hizo el pedido según el span de servidor (sin el prefijo IPv6 de IPv4)."""
    raw = (
        a.get("client.address")
        or a.get("http.client_ip")
        or a.get("network.peer.address")
        or a.get("net.sock.peer.addr")
        or a.get("net.peer.ip")
        or ""
    )
    raw = raw.removeprefix("::ffff:")
    return raw if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", raw) else ""


def _target(a: dict[str, str]) -> str:
    """Ruta y query del pedido, con valores sensibles enmascarados."""
    full = a.get("url.full") or a.get("http.url") or ""
    if full:
        parsed = urllib.parse.urlsplit(full)
        path, query = parsed.path, parsed.query
    else:
        path = a.get("url.path") or a.get("http.target", "").split("?")[0]
        query = a.get("url.query") or (
            a.get("http.target", "").split("?", 1)[1] if "?" in a.get("http.target", "") else ""
        )
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    q = "&".join(f"{k}={mask(k, v)}" for k, v in pairs)
    return masked_path(path) + (f"?{q}" if q else "")


def _children(spans: list[Span]) -> dict[str, list[Span]]:
    out: dict[str, list[Span]] = {}
    for s in spans:
        if s.parent_id and s.parent_id != s.span_id:
            out.setdefault(s.parent_id, []).append(s)
    for items in out.values():
        items.sort(key=lambda x: x.start)
    return out


def _has_error_below(span: Span, children: dict[str, list[Span]], memo: dict[str, bool]) -> bool:
    if span.span_id in memo:
        return memo[span.span_id]
    memo[span.span_id] = False  # corta ciclos
    result = any(c.error or _has_error_below(c, children, memo) for c in children.get(span.span_id, []))
    memo[span.span_id] = result
    return result


def pick_target(spans: list[Span], span_id: str | None) -> Span | None:
    """El span pedido; si no hay, donde nace el error (con excepción si hay, si no el más profundo)."""
    by_id = {s.span_id: s for s in spans}
    if span_id and span_id.lower() in by_id:
        return by_id[span_id.lower()]
    children = _children(spans)
    memo: dict[str, bool] = {}
    origins = [s for s in spans if s.error and not _has_error_below(s, children, memo)]
    if not origins:
        return None
    return sorted(origins, key=lambda s: (not s.exceptions, s.kind != "server", s.start))[0]


def _ancestors(target: Span, by_id: dict[str, Span]) -> list[Span]:
    path = [target]
    seen = {target.span_id}
    cur = target
    while cur.parent_id and cur.parent_id in by_id and cur.parent_id not in seen:
        cur = by_id[cur.parent_id]
        seen.add(cur.span_id)
        path.append(cur)
    return list(reversed(path))


def _error_path_down(target: Span, children: dict[str, list[Span]]) -> list[Span]:
    """Desde el elegido, siguiendo el primer hijo con error (o con error debajo) hasta donde nace."""
    memo: dict[str, bool] = {}
    out: list[Span] = []
    cur = target
    seen = {target.span_id}
    while True:
        kids = [c for c in children.get(cur.span_id, []) if c.error or _has_error_below(c, children, memo)]
        if not kids:
            # Una llamada sin error marcado pero con 5xx/4xx también es parte del camino.
            kids = [c for c in children.get(cur.span_id, []) if (_status_code(c.attrs) or 0) >= 500]
        if not kids or kids[0].span_id in seen:
            return out
        cur = kids[0]
        seen.add(cur.span_id)
        out.append(cur)


def _keep(s: Span, target: Span) -> bool:
    return (
        s.span_id == target.span_id
        or s.kind in ("server", "client", "consumer", "producer")
        or s.error
        or bool(s.exceptions)
    )


def step_of(s: Span, children: dict[str, list[Span]], hosts: dict[str, str] | None = None) -> dict[str, Any]:
    a = s.attrs
    step: dict[str, Any] = {
        "span_id": s.span_id,
        "service": s.service,
        "kind": s.kind,
        "name": s.name,
        "duration_ms": s.duration_ms,
        "error": s.error,
    }
    method = a.get("http.request.method") or a.get("http.method")
    if method:
        step["method"] = method
    if a.get("http.route"):
        step["route"] = a["http.route"]
    code = _status_code(a)
    if code is not None:
        step["status_code"] = code
    if s.message:
        step["message"] = s.message
    if s.kind == "client" and (a.get("server.address") or a.get("url.full") or a.get("net.peer.name")):
        host = (
            a.get("server.address")
            or a.get("net.peer.name")
            or urllib.parse.urlsplit(a.get("url.full", "")).hostname
            or ""
        )
        step["calls"] = callee_of(host, hosts)
        step["host"] = host
        step["target"] = _target(a)
        callee_spans = [c for c in children.get(s.span_id, []) if c.kind == "server"]
        step["reached"] = bool(callee_spans)
    elif s.kind == "server":
        target = _target(a)
        if target and target != "/":
            step["target"] = target
        # Quién llamó (sirve cuando el llamador no está trazado: la raíz de la traza es este servidor).
        client = client_address(a)
        if client:
            step["client_address"] = client
        if a.get("user_agent.original") or a.get("http.user_agent"):
            step["user_agent"] = scrub(a.get("user_agent.original") or a.get("http.user_agent", ""), 120)
    db_system = a.get("db.system.name") or a.get("db.system")
    if db_system:
        step["db"] = {
            "system": db_system,
            "operation": a.get("db.operation.name") or a.get("db.operation", ""),
            "collection": a.get("db.collection.name") or a.get("db.mongodb.collection", ""),
            "namespace": a.get("db.namespace") or a.get("db.name", ""),
            "query": scrub(a.get("db.query.text") or a.get("db.statement", ""), 300),
        }
    if s.exceptions:
        step["exceptions"] = [asdict(e) for e in s.exceptions]
    return step


#: Cuántas llamadas de debajo del span donde nace el error se muestran (las primeras, en orden).
MAX_ORIGIN_CALLS = 15


def _descendants(span: Span, children: dict[str, list[Span]]) -> list[Span]:
    out: list[Span] = []
    stack = list(reversed(children.get(span.span_id, [])))
    seen = {span.span_id}
    while stack:
        cur = stack.pop()
        if cur.span_id in seen:
            continue
        seen.add(cur.span_id)
        out.append(cur)
        stack.extend(reversed(children.get(cur.span_id, [])))
    return out


def origin_calls(
    origin: Span, children: dict[str, list[Span]], skip: set[str], hosts: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Las llamadas que hizo el span donde nace el error, aunque hayan andado.

    El camino del error se corta ahí, pero lo que ese servicio llamó (y qué le respondieron) es justo lo que dice
    si el error vino de abajo o nació en él después de recibir las respuestas."""
    out: list[dict[str, Any]] = []
    for s in sorted(_descendants(origin, children), key=lambda x: x.start):
        if s.kind != "client" or s.span_id in skip:
            continue
        st = step_of(s, children, hosts)
        if not st.get("calls"):
            continue
        callee = next((c for c in children.get(s.span_id, []) if c.kind == "server"), None)
        call: dict[str, Any] = {
            "span_id": st["span_id"],
            "name": st["name"],
            "caller": st["service"],
            "callee": callee.service if callee is not None else st["calls"],
            "host": st.get("host", ""),
            "method": st.get("method", ""),
            "target": st.get("target", ""),
            "status_code": st.get("status_code"),
            "duration_ms": st["duration_ms"],
            "reached": st.get("reached", False),
            "error": st["error"] or (st.get("status_code") or 0) >= 500,
        }
        if callee is not None:
            call["callee_endpoint"] = callee.name
        if st.get("db"):
            call["db"] = st["db"]
        out.append(call)
        if len(out) >= MAX_ORIGIN_CALLS:
            break
    return out


#: Rutas por destino que se muestran para comparar una llamada que falló con las demás al mismo servicio.
MAX_ROUTES = 8


def _route_key(s: Span, hosts: dict[str, str] | None = None) -> tuple[str, str, str] | None:
    """(destino, método, ruta con ids como {id}) de un span de cliente HTTP; None si no lo es."""
    a = s.attrs
    full = a.get("url.full") or a.get("http.url") or ""
    host = a.get("server.address") or a.get("net.peer.name") or urllib.parse.urlsplit(full).hostname or ""
    method = a.get("http.request.method") or a.get("http.method") or ""
    if s.kind != "client" or not host or not method:
        return None
    path = urllib.parse.urlsplit(full).path if full else a.get("url.path") or a.get("http.target", "").split("?")[0]
    return callee_of(host, hosts), method, masked_path(templatize(path or "/")[0])


def call_routes(
    spans: list[Span],
    failing: list[dict[str, Any]],
    children: dict[str, list[Span]] | None = None,
    hosts: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Para cada destino de una llamada que falló: todas las llamadas del mismo servicio a ese destino en la
    traza, por ruta y código. Separa "esa ruta falla siempre" de "falla el servicio o la credencial" y de
    "la misma ruta a veces anda" (dato o momento)."""
    pairs = list(dict.fromkeys((c["caller"], c["callee"]) for c in failing))
    out: list[dict[str, Any]] = []
    for caller, callee in pairs:
        counts: dict[tuple[str, str], dict[str, int]] = {}
        served_by: dict[str, int] = {}
        for s in spans:
            key = _route_key(s, hosts) if s.service == caller else None
            if key is None or key[0] != callee:
                continue
            for c in (children or {}).get(s.span_id, []):
                if c.kind == "server":
                    served_by[c.service] = served_by.get(c.service, 0) + 1
            code = str(_status_code(s.attrs) or ("error" if s.error else "ok"))
            codes = counts.setdefault((key[1], key[2]), {})
            codes[code] = codes.get(code, 0) + 1
        routes = [
            {"method": m, "path": p, "count": sum(c.values()), "codes": c}
            for (m, p), c in sorted(counts.items(), key=lambda kv: -sum(kv[1].values()))
        ]
        if routes:
            group: dict[str, Any] = {"caller": caller, "callee": callee, "routes": routes[:MAX_ROUTES]}
            if served_by:
                # El nombre del servicio en las trazas (back-partners) puede no ser el del host (ms-back-partners).
                group["service"] = max(served_by, key=lambda k: served_by[k])
            out.append(group)
    return out


def build_chain(spans: list[Span], span_id: str | None = None) -> dict[str, Any]:
    by_id = {s.span_id: s for s in spans}
    target = pick_target(spans, span_id)
    if target is None:
        return {"found": False, "reason": "La traza no tiene spans con error", "spans": len(spans)}
    children = _children(spans)
    path = _ancestors(target, by_id) + _error_path_down(target, children)
    kept = [s for s in path if _keep(s, target)]
    if len(kept) > MAX_STEPS:
        # Siempre quedan la raíz, el elegido y el final; del medio, los más cercanos al elegido.
        i = next(i for i, s in enumerate(kept) if s.span_id == target.span_id)
        keep_ids = {kept[0].span_id, kept[-1].span_id, target.span_id}
        lo, hi = i, i
        while len(keep_ids) < MAX_STEPS and (lo > 0 or hi < len(kept) - 1):
            lo, hi = max(lo - 1, 0), min(hi + 1, len(kept) - 1)
            keep_ids |= {kept[lo].span_id, kept[hi].span_id}
        kept = [s for s in kept if s.span_id in keep_ids]
    hosts = learned_hosts(spans, children)
    steps = [step_of(s, children, hosts) for s in kept]
    origin = next((st for st in reversed(steps) if st.get("exceptions")), None) or next(
        (st for st in reversed(steps) if st["error"]), steps[-1]
    )
    calls = [
        {
            "span_id": st["span_id"],
            "name": st["name"],
            "caller": st["service"],
            "callee": st["calls"],
            "host": st.get("host", ""),
            "method": st.get("method", ""),
            "target": st.get("target", ""),
            "status_code": st.get("status_code"),
            "reached": st.get("reached", False),
            "error": st["error"] or (st.get("status_code") or 0) >= 500,
        }
        for st in steps
        if st.get("calls")
    ]
    below = origin_calls(by_id[origin["span_id"]], children, {s.span_id for s in kept}, hosts)
    routes = call_routes(
        spans, [c for c in calls + below if c["error"] or (c.get("status_code") or 0) >= 400], children, hosts
    )
    return {
        "found": True,
        "target_span": target.span_id,
        "origin_span": origin["span_id"],
        "at": target.start,
        # Solo los llamados con spans propios: un host o una IP sin trazas no es un servicio con código.
        "services": list(
            dict.fromkeys(
                [st["service"] for st in steps]
                + [c["callee"] for c in below if "callee_endpoint" in c]
                + [g["service"] for g in routes if g.get("service")]
            )
        ),
        "steps": steps,
        "calls": calls,
        "origin_calls": below,
        "call_routes": routes,
        "spans": len(spans),
    }


# --- señales ---------------------------------------------------------------------------------------

#: Mensajes de error comunes y lo que suelen querer decir (pista, no veredicto).
KNOWN_ERRORS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"Unexpected token < in JSON|is not valid JSON|<!DOCTYPE|Unexpected token '<'", re.I),
        "Se parseó como JSON una respuesta HTML (casi siempre la página de error de un balanceador o proxy): "
        "el código no revisa el código de estado antes de parsear.",
    ),
    (
        re.compile(r"Cannot read propert(?:y|ies) of (undefined|null)", re.I),
        "Se accedió a un campo de algo que vino vacío: un dato que se suponía presente no llegó (respuesta, "
        "documento o parámetro).",
    ),
    (
        re.compile(r"Cast to (ObjectId|Number|Date) failed|CastError", re.I),
        "Mongoose no pudo convertir un valor al tipo del esquema: llegó un dato con otro tipo o formato.",
    ),
    (
        re.compile(r"Unexpected end of JSON input", re.I),
        "Se parseó como JSON una respuesta vacía: el servicio llamado respondió sin cuerpo (res.send() sin "
        "argumento, spread de un array vacío, 204) o se cortó. Mirá qué devuelve su handler cuando no hay datos: "
        "si depende del dato, reintentar no lo arregla.",
    ),
    (
        re.compile(r"openapi\.validation|request/(body|query|params)\S* must", re.I),
        "Lo rechazó la validación OpenAPI (express-openapi-validator) contra el spec del servicio, antes del "
        "handler: buscá el schema del endpoint en el repo (src/openapi, archivos con el path o el operationId). "
        "Cada 'must NOT be valid' es una restricción 'not:' (reglas condicionales: buscá 'not:' en los schemas) y "
        "'must match exactly one schema in oneOf' suele ser consecuencia de ellas. Si el body es un documento "
        "leído y reenviado entero, un dato viejo que no cumple una regla nueva falla solo al escribir.",
    ),
    (re.compile(r"E11000 duplicate key", re.I), "Inserción duplicada contra un índice único."),
    (re.compile(r"ECONNREFUSED", re.I), "El destino rechazó la conexión: no estaba escuchando en ese momento."),
    (re.compile(r"ETIMEDOUT|ESOCKETTIMEDOUT|timeout of \d+ms exceeded|timed out", re.I), "Venció el tiempo de espera."),
    (re.compile(r"ECONNRESET|socket hang up", re.I), "El otro lado cortó la conexión a mitad del pedido."),
    (
        re.compile(r"is not a function", re.I),
        "Se llamó como función algo que no lo es (tipo inesperado o import roto).",
    ),
    (re.compile(r"ValidationError|validation failed", re.I), "El dato no pasó la validación del esquema."),
]


#: Qué quiere decir cada código cuando lo devuelve el balanceador sin que la aplicación procese el pedido.
UNREACHED_MEANING = {
    502: "Un 502 sin respuesta es que el destino cortó la conexión o respondió algo inválido (no que falten "
    "destinos sanos, que es 503): suele ser una tarea saturada, reiniciándose o que cierra la conexión antes que "
    "el balanceador. Conviene ver a qué tarea fue (logs del ALB) y si las demás de {callee} fallan igual.",
    503: "Un 503 del balanceador es que {callee} no tenía destinos sanos en ese momento (caído o en un deploy).",
    504: "Un 504 es que {callee} no respondió dentro del tiempo del balanceador.",
}


def signals(chain: dict[str, Any]) -> list[dict[str, str]]:
    """Lo que la traza sola ya dice. Cada señal: `kind` y `text`."""
    if not chain.get("found"):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, text: str) -> None:
        if text not in seen:
            seen.add(text)
            out.append({"kind": kind, "text": text})

    failing = [c for c in chain["calls"] if c["error"]]
    if len(failing) > 1:
        # Las de arriba solo devuelven lo que les pasó abajo: se nombra el recorrido y dónde nace.
        names = [failing[0]["caller"]] + [c["callee"] for c in failing]
        hops = " ← ".join(n for i, n in enumerate(names) if i == 0 or n != names[i - 1])
        add(
            "propagacion",
            f"El error sube por la cadena ({hops}): los de arriba solo devuelven lo que les pasó abajo; "
            f"nace en la llamada de {failing[-1]['caller']} a {failing[-1]['callee']}.",
        )
    for call in chain["calls"]:
        code = call.get("status_code") or 0
        if call["error"] and failing and call is not failing[-1] and call["reached"]:
            continue
        if call["error"] and not call["reached"] and code in UNREACHED_MEANING:
            add(
                "no_llego",
                f"El pedido de {call['caller']} a {call['callee']} ({call['method']} {call['target']}) no se llegó a "
                f"procesar: no hay span de {call['callee']} y el {code} lo devolvió el balanceador. "
                f"{UNREACHED_MEANING[code].format(callee=call['callee'])}",
            )
        elif call["error"] and code >= 500 and call["reached"]:
            add(
                "falla_llamado",
                f"{call['callee']} respondió {code} a {call['caller']}: el error está del lado de {call['callee']}.",
            )
        elif 400 <= code < 500:
            add(
                "rechazo",
                f"{call['callee']} rechazó el pedido de {call['caller']} con {code}: lo que mandó {call['caller']} "
                "no cumple lo que espera (datos, permisos o ruta).",
            )
    _origin_call_signals(chain, add)
    _route_signals(chain, add)
    for st in chain["steps"]:
        texts = [st.get("message", "")] + [e.get("message", "") for e in st.get("exceptions", [])]
        for pattern, hint in KNOWN_ERRORS:
            if any(pattern.search(t or "") for t in texts):
                add("patron", f"{st['service']}: {hint}")
        for exc in st.get("exceptions", []):
            if "Promise.all" in exc.get("notes", ()):
                add(
                    "promise_all",
                    f"{st['service']}: la falla ocurre dentro de un Promise.all; una sola llamada que falla hace "
                    "fallar todo el pedido (Promise.allSettled o manejar el error de cada una lo evita).",
                )
    return out


def _origin_call_signals(chain: dict[str, Any], add: Any) -> None:
    """Qué dicen las llamadas de debajo de donde nace el error: si todas anduvieron, nace ahí."""
    below = chain.get("origin_calls") or []
    origin = next((st for st in chain["steps"] if st["span_id"] == chain["origin_span"]), None)
    if not below or origin is None:
        return
    for c in below:
        code = c.get("status_code") or 0
        if 400 <= code < 500:
            add(
                "rechazo",
                f"{c['callee']} rechazó el pedido de {c['caller']} con {code} ({c['method']} {c['target']}): "
                f"lo que mandó {c['caller']} no cumple lo que espera.",
            )
    # Para el veredicto cuentan las llamadas del propio servicio, no las de los saltos siguientes.
    direct = [c for c in below if c["caller"] == origin["service"]]
    ok = [c for c in direct if not c["error"] and (c.get("status_code") or 0) < 400]
    code = origin.get("status_code") or 0
    if direct and origin["error"] and len(ok) == len(direct) and code >= 500:
        codes: dict[str, list[str]] = {}
        for c in direct:
            codes.setdefault(c["callee"], []).append(str(c["status_code"] or "ok"))
        done = ", ".join(f"{name} {'/'.join(dict.fromkeys(cs))}" for name, cs in codes.items())
        callees = ", ".join(codes)
        add(
            "falla_despues",
            f"{origin['service']} devolvió {code}, pero todo lo que llamó respondió bien ({done}): el error nace en "
            f"{origin['service']} después de recibir las respuestas (al procesarlas o armar la suya), no en {callees}.",
        )


def _failed(code: str) -> bool:
    return code == "error" or (code.isdigit() and int(code) >= 400)


def _route_signals(chain: dict[str, Any], add: Any) -> None:
    """Compara la ruta que falló con las demás llamadas al mismo destino dentro de la traza."""
    failing = [
        c for c in chain["calls"] + chain.get("origin_calls", []) if c["error"] or (c.get("status_code") or 0) >= 400
    ]
    for group in chain.get("call_routes") or []:
        for call in [c for c in failing if (c["caller"], c["callee"]) == (group["caller"], group["callee"])][:1]:
            key = _route_key_of_call(call)
            mine = next((r for r in group["routes"] if (r["method"], r["path"]) == key), None)
            if mine is None:
                continue
            bad = sum(n for code, n in mine["codes"].items() if _failed(code))
            good = mine["count"] - bad
            others = [r for r in group["routes"] if r is not mine]
            others_ok = [r for r in others if not any(_failed(c) for c in r["codes"])]
            name = f"{mine['method']} {mine['path']}"
            codes = "/".join(c for c in mine["codes"] if _failed(c))
            if good == 0 and others and len(others_ok) == len(others):
                listed = ", ".join(
                    f"{r['method']} {r['path']} {r['count']} × {'/'.join(r['codes'])}" for r in others_ok[:4]
                )
                add(
                    "ruta",
                    f"De las llamadas de {group['caller']} a {group['callee']} en esta traza, {name} falló las "
                    f"{bad} veces ({codes}) y las otras rutas al mismo servicio anduvieron ({listed}): falla esa "
                    "ruta siempre (permiso, credencial o forma del pedido que exige esa ruta), no el servicio ni la "
                    "conexión en general.",
                )
            elif good > 0 and bad > 0:
                add(
                    "ruta",
                    f"En esta traza {group['caller']} llamó {mine['count']} veces a {group['callee']} {name}: anduvo "
                    f"{good} y falló {bad} ({codes}). La misma ruta a veces anda: depende del dato o del momento.",
                )
            elif good == 0 and not others_ok and bad > 1:
                add(
                    "ruta",
                    f"Todas las llamadas de {group['caller']} a {group['callee']} en esta traza fallaron "
                    f"({name}: {bad}): falla el destino o lo que {group['caller']} manda en todas.",
                )


def _route_key_of_call(call: dict[str, Any]) -> tuple[str, str]:
    path = (call.get("target") or "/").split("?")[0]
    return call.get("method", ""), masked_path(templatize(path)[0])
