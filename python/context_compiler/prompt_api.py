"""Prompt registry routes (Confident AI parity Task 8). Registered by dashboard/server.py with one call
(register_routes); every route is in ROUTE_PERMISSIONS (`read`) and ROUTE_SCOPES (`catalog`: the handler decides, with
Rust, in the workspace named by X-CC-Workspace, default ws_default). A prompt is a catalog asset of kind `prompt` in a
namespace; every route that names one carries `?namespace=<ns id>` (names are unique per namespace, not globally).

- `GET /api/prompts/schema`: the label rules and limits for forms and dropdowns (reserved labels `production`,
  `staging`, `latest`; `latest` is computed and never set).
- `GET /api/prompts?namespace=`: the prompts the caller may browse there (metadata only).
- `POST /api/prompts {"name", "namespace_id"}`: register a prompt (manage on the namespace).
- `GET /api/prompts/{name}?namespace=`: versions (number, id, author, time, variable names) and labels; needs read.
- `POST /api/prompts/{name}/versions {"template", "params"?, "base"}`: append a version; the same content is
  answered 200 `created: false` with the existing version (idempotent by hash); a stale `base` is 409.
- `PUT /api/prompts/{name}/labels/{label} {"version", "base"}`: point a label at a version (`base` = the version it
  points at now, 0 when new).
- `POST /api/prompts/{name}/rollback?label= {"to", "base"}`: move a label back to an earlier version.
- `GET /api/prompts/{name}/resolve?label=|version=`: `{"prompt_id", "version", "version_id", "label", "mode",
  "template", "params"}`; no selector means `latest`; needs read. A reference-mode prompt answers
  `{"prompt_id", "version", "version_id", "label", "mode": "reference", "content_hash", "variables", "ref_label"}`:
  never text (there is none).

Reference mode (Task 8b): `POST /api/prompts` takes `"mode": "inline" | "reference"` (default inline), fixed for the
prompt's life (no route takes a mode afterwards). A reference prompt's versions are reported as `{"content_hash",
"variables", "ref_label"?, "base"}` (`prompt_registry.content_hash` computes them from the text in the owner's CI).

Secret scan: before a save is stored, the template, the params, a label name and a `ref_label` are scanned with the
guard's secret detector (Rust). A finding is 422 `{"error": "secret_in_prompt", "count", "findings": [{"kind",
"line", "via", "where"}]}`: kinds and line numbers only, never the value, and nothing is stored. It runs in every
install mode, after the access decision (a caller who may not change the prompt gets 403/404, never a scan answer).
The instance setting `CC_PROMPT_SECRET_SCAN_OVERRIDE` (off by default, admin-editable) lets such a save through and
writes the audit row `prompt_secret_scan_overridden` (actor, prompt, kinds, lines; never the value).

The decisions (who may do what, names, labels, templates, hashing, the next state and the audit event) are Rust's, in
`_core.catalog_handle` contract 8; this module validates the request shape, finds the asset, and calls
`prompt_registry.write`, which makes the read-modify-write atomic. An outsider who cannot even browse the prompt gets
404 (never a 403 that confirms it exists); someone who may browse but not read or manage gets 403. A request is
refused before anything is stored when the body is not an application/json object (415, 400), is over the size cap
(413), repeats a key (400) or carries a field the route does not take (400). Writes are rate-capped per principal
(429). No prompt body is ever logged, put in an audit row or returned by a route other than resolve."""
from __future__ import annotations

import collections
import logging
import threading
import time
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store
from context_compiler import instance_settings
from context_compiler import prompt_registry as pr
from context_compiler.catalog_api import NODE_ID, _bad, _ok, _principal_dict
from context_compiler.tool_access_api import _ToolSnapshotCache

logger = logging.getLogger("context_compiler.prompt_api")

#: The request body cap in bytes: a 64 KiB template, JSON-escaped, fits; anything larger is 413.
MAX_BODY = 256 * 1024
#: Writes per principal per minute (a template save is cheap but unbounded writes grow the state).
WRITES_PER_MINUTE = 120
MAX_ROWS = 1000
LABEL_MAX = 64
MAX_INT = 2 ** 31 - 1

#: Core error code to HTTP status; everything not listed is a 400 with the code.
STATUS = {"stale_base": 409, "unknown_version": 404, "unknown_label": 404, "unknown_prompt": 404,
          "not_a_prompt": 404, "too_large": 413, "body_too_large": 413, "params_too_large": 413,
          "render_too_large": 413, "prompt_state_too_large": 413, "too_many_labels": 422, "too_many_versions": 422,
          "secret_in_prompt": 422,
          "labelled_version": 409, "archived_version": 409, "nothing_to_archive": 409, "cannot_archive_latest": 422, "corrupt_state": 503, "state_asset_mismatch": 503, "engine_error": 503, "unsupported_core": 503}

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)

_limits: dict = {}
_limits_lock = threading.Lock()


def reset_write_limits() -> None:
    with _limits_lock:
        _limits.clear()


def _limited(sub: str) -> bool:
    """True when `sub` has used its writes for the last minute (counts this attempt). A per-process soft cap: with
    several dashboard replicas the effective cap is the replica count times WRITES_PER_MINUTE. Only requests that
    passed validation and authorisation are counted, and each principal has a bucket of its own."""
    now = time.monotonic()
    with _limits_lock:
        q = _limits.setdefault(sub, collections.deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= WRITES_PER_MINUTE:
            return True
        q.append(now)
        if len(_limits) > 10000:  # bounded: drop idle principals
            for k in [k for k, v in _limits.items() if not v or now - v[-1] > 60]:
                _limits.pop(k, None)
        return False


class _Reply(Exception):
    """An early answer: status and JSON body."""

    def __init__(self, status: int, body: dict):
        super().__init__(status)
        self.status, self.body = status, body


def _fail(status: int, error: str, **more: Any) -> _Reply:
    return _Reply(status, {"error": error, **more})


def _pairs(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("repeated key")
        out[k] = v
    return out


async def _body(request: Request, allowed: frozenset) -> dict:
    """The JSON object body: application/json only (415), at most MAX_BODY bytes (413), no repeated key at any depth
    and no field outside `allowed` (400)."""
    import json
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise _fail(415, "Content-Type must be application/json")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        raise _fail(413, "request body too large")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise _fail(413, "request body too large")
    try:
        body = json.loads(bytes(raw), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise _fail(400, "invalid JSON body") from None
    if not isinstance(body, dict):
        raise _fail(400, "body must be a JSON object")
    if set(body) - allowed:
        raise _fail(400, "unknown field")
    return body


def _query(request: Request, allowed: frozenset) -> dict:
    """The query as a dict: a repeated or unknown key is 400."""
    out: dict = {}
    for k, v in request.query_params.multi_items():
        if k in out or k not in allowed:
            raise _fail(400, "invalid query")
        out[k] = v
    return out


def _namespace(q: dict) -> str:
    ns = q.get("namespace")
    if not isinstance(ns, str) or not ns.startswith("ns_") or not NODE_ID.match(ns):
        raise _fail(400, "namespace must be a namespace id")
    return ns


def _int(body: dict, key: str, low: int) -> int:
    v = body.get(key)
    if type(v) is not int or v < low or v > MAX_INT:  # bool and float are not ints here
        raise _fail(400, "base_required" if key == "base" and key not in body else f"invalid {key}")
    return v


def _core_error(out: dict) -> _Reply:
    code = str(out.get("error") or "engine_error")
    status = STATUS.get(code, 400)
    if status >= 500:
        return _fail(status, "prompt registry unavailable")
    extra = {"latest": out["latest"]} if code == "stale_base" and "latest" in out else {}
    if code == "prompt_state_too_large":
        extra["hint"] = ("this prompt's stored versions are at the size limit; archive old unlabelled versions "
                         "(POST /api/prompts/{name}/archive) or split the prompt")
    return _fail(status, code, **extra)


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None) -> None:
    def cache() -> _ToolSnapshotCache:
        mode = getattr(app.state, "install_mode", "local")
        c = getattr(app.state, "tool_snapshot_cache", None)
        if c is None or c.mode != mode:
            c = app.state.tool_snapshot_cache = _ToolSnapshotCache(mode)
        return c

    def me() -> str:
        return str(_principal_dict().get("sub") or "")

    def run(fn: Callable, write: bool):
        """fn(conn) in one transaction: a dict is the answer (committed when `write`), `_Reply` is an early answer
        (rolled back). Never raises."""
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        if write and getattr(db, "read_only", False):
            return _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                try:
                    out = fn(conn)
                except _Reply:
                    conn.rollback()
                    raise
                if write:
                    conn.commit()
                else:
                    conn.rollback()
                return _ok(out)
        except _Reply as r:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=r.status, content=r.body)
        except catalog_store.ConnectorOwned:
            return _bad(409, "connector_owned")
        except catalog_store.CatalogWriteError as e:  # fixed messages, never the input
            return _bad(400, str(e))
        except pr.PromptStoreError as e:
            if "unavailable" in str(e):  # the secret scan cannot run (an old core): fail closed, nothing stored
                return _bad(503, str(e))
            return _bad(409 if "exists" in str(e) else 400, str(e))
        except catalog.CatalogError:
            return _bad(503, "prompt registry unavailable")
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN or a body
            logger.warning("prompt request failed: %s", type(e).__name__)
            return _bad(503, "prompt request failed")

    async def record(request: Request, action: str, resource: str, detail: str = "") -> None:
        """The request-level audit row (actor, ids, counts; never a body); the durable event is in the store."""
        if audit is None:
            return
        try:
            await audit(me() or "unknown", action, resource, request, detail[:1000])
        except Exception as e:  # noqa: BLE001 - auditing never breaks a committed write's answer
            logger.warning("prompt audit failed: %s", type(e).__name__)

    def caller(conn: Any) -> tuple:
        """(snapshot, [the caller's principal2]) on the shared snapshot."""
        from context_compiler.dashboard import scope
        snap = cache().get(conn)[0]
        return snap, [scope.principal_of(conn, _principal_dict())[1]]

    def refuse(snap: Any, chain: list, workspace: str, asset: str, browse_ok: Callable) -> _Reply:
        return _fail(403, "forbidden") if browse_ok() else _fail(404, "no such prompt")

    def target(conn: Any, request: Request, name: str, ns: str, need: str) -> tuple:
        """(snapshot, chain, workspace, asset id): the prompt exists in the namespace and the caller may `need` it
        there. Not found, or not even browsable: 404; browsable but not allowed: 403."""
        from context_compiler.dashboard import scope
        if not pr.valid_name(name):
            raise _fail(404, "no such prompt")
        workspace = scope.request_workspace(request.headers)
        asset = pr.find(conn, ns, name)
        if asset is None:
            raise _fail(404, "no such prompt")
        snap, chain = caller(conn)
        if catalog.asset_decide(snap, chain, workspace, asset, need)["allowed"]:
            return snap, chain, workspace, asset
        raise refuse(snap, chain, workspace, asset,
                     lambda: catalog.asset_decide(snap, chain, workspace, asset, "browse")["allowed"])

    def version_meta(v: dict) -> dict:
        params = v.get("params") if isinstance(v.get("params"), dict) else {}
        return {"number": v.get("number"), "id": v.get("id"), "created_by": v.get("created_by"),
                "created_at_ms": v.get("created_at_ms"), "variables": list(params.get("variables") or []),
                "ref_label": v.get("ref_label"), "archived": v.get("archived") is True}

    # ── Reads ──

    @app.get("/api/prompts/schema")
    def prompt_schema():
        return {"labels": list(pr.RESERVED_LABELS), "reserved_labels": list(pr.RESERVED_LABELS),
                "computed_labels": list(pr.COMPUTED_LABELS), "label_pattern": pr.LABEL_PATTERN,
                "name_pattern": pr.NAME.pattern, "modes": list(pr.MODES),
                "secret_scan": {"blocks": True, "override_setting": pr.SECRET_OVERRIDE_SETTING,
                                "override_on": instance_settings.flag_on(pr.SECRET_OVERRIDE_SETTING)},
                **pr.LIMITS}

    @app.get("/api/prompts")
    def prompt_list(request: Request):
        try:
            ns = _namespace(_query(request, frozenset({"namespace"})))
        except _Reply as r:
            return _bad(r.status, r.body["error"])
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)

        def one(conn):
            snap, chain = caller(conn)
            rows = [r for r in pr.list_in(conn, ns, MAX_ROWS)
                    if catalog.asset_decide(snap, chain, workspace, r["asset_id"], "browse")["allowed"]]
            answer = []
            for r in rows:  # versions and labels (what production points at) are read-level; browse sees the name
                row = {"prompt_id": r["asset_id"], "name": r["name"], "namespace_id": ns}
                if catalog.asset_decide(snap, chain, workspace, r["asset_id"], "read")["allowed"]:
                    row.update(versions=r["versions"], labels=r["labels"], mode=r["mode"])
                # the same decision a write makes (`manage` on the asset): a page shows write controls only when it is true
                row["can_manage"] = bool(catalog.asset_decide(snap, chain, workspace, r["asset_id"], "manage")["allowed"])
                answer.append(row)
            # `can_manage` of the namespace: whether this caller may register a prompt here (POST /api/prompts)
            return {"prompts": answer, "can_manage": bool(catalog.ws_decide(snap, chain, workspace, ns, "manage")["allowed"])}

        return run(one, False)

    @app.get("/api/prompts/{name}/resolve")
    def prompt_resolve(name: str, request: Request):
        try:
            q = _query(request, frozenset({"namespace", "label", "version"}))
            ns = _namespace(q)
            label, version = q.get("label"), q.get("version")
            if label is not None and version is not None:
                raise _fail(400, "give label or version, not both")
            if label is not None and not (0 < len(label) <= LABEL_MAX):
                raise _fail(400, "invalid label")
            if version is not None and not (version.isascii() and version.isdigit() and len(version) <= 9):
                raise _fail(400, "invalid version")
        except _Reply as r:
            return _bad(r.status, r.body["error"])
        selector = f"{name}#{version}" if version is not None else f"{name}@{label or 'latest'}"

        def one(conn):
            snap, chain, workspace, asset = target(conn, request, name, ns, "read")
            state = pr.read_state(conn, asset)
            if state is None:
                raise _fail(404, "no such prompt")
            out = pr.ask(snap, "prompt_resolve", chain, workspace, asset, state, selector=selector)
            if out.get("ok") is not True:
                raise _core_error(out)
            if out.get("allowed") is not True:
                raise _fail(403, "forbidden")
            v = out["version"]
            head = {"prompt_id": asset, "version": v["number"], "version_id": v["id"],
                    "label": None if version is not None else (label or "latest")}
            if v.get("mode") == "reference" or pr.mode_of(state) == "reference":
                params = v.get("params") if isinstance(v.get("params"), dict) else {}
                return {**head, "mode": "reference", "content_hash": v["id"],
                        "variables": list(params.get("variables") or []), "ref_label": v.get("ref_label")}
            return {**head, "mode": "inline", "template": v["template"], "params": v["params"]}

        return run(one, False)

    @app.get("/api/prompts/{name}")
    def prompt_detail(name: str, request: Request):
        try:
            ns = _namespace(_query(request, frozenset({"namespace"})))
        except _Reply as r:
            return _bad(r.status, r.body["error"])

        def one(conn):
            snap, chain, workspace, asset = target(conn, request, name, ns, "read")
            state = pr.read_state(conn, asset) or {}
            return {"prompt_id": asset, "name": name, "namespace_id": ns, "mode": pr.mode_of(state),
                    "versions": [version_meta(v) for v in state.get("versions") or []],
                    "labels": state.get("labels") or {},
                    "can_manage": bool(catalog.asset_decide(snap, chain, workspace, asset, "manage")["allowed"])}

        return run(one, False)

    # ── Writes ──

    @app.post("/api/prompts")
    async def prompt_create(request: Request):
        try:
            if not me():
                raise _fail(401, "authentication required")
            if not catalog.core_supports_prompts():
                raise _fail(503, "prompt registry unavailable")
            _query(request, frozenset())
            body = await _body(request, frozenset({"name", "namespace_id", "mode"}))
            name, ns = body.get("name"), body.get("namespace_id")
            mode = body.get("mode", "inline")
            if mode not in pr.MODES:
                raise _fail(400, "mode must be inline or reference")
            if not pr.valid_name(name):
                raise _fail(400, "name must be 1-64 of a-z 0-9 _ - starting with a letter")
            if not isinstance(ns, str) or not ns.startswith("ns_") or not NODE_ID.match(ns):
                raise _fail(400, "invalid namespace_id")
        except _Reply as r:
            return _bad(r.status, r.body["error"])
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)
        actor = me() or "unknown"

        def one(conn):
            snap, chain = caller(conn)
            if not catalog.ws_decide(snap, chain, workspace, ns, "manage")["allowed"]:
                raise refuse(snap, chain, workspace, ns,
                             lambda: catalog.ws_decide(snap, chain, workspace, ns, "browse")["allowed"])
            if _limited(actor):
                raise _fail(429, "too many prompt writes; try again in a minute")
            return {"ok": True, "prompt_id": pr.create(conn, ns, name, actor, mode), "name": name, "namespace_id": ns,
                    "mode": mode}

        out = await run_in_threadpool(run, one, True)
        if out.status_code == 200:
            import json
            await record(request, "prompt_create", json.loads(out.body)["prompt_id"],
                         f"namespace={ns} name={name} mode={mode}")
        return out

    async def change(request: Request, name: str, op: str, allowed: frozenset, query: frozenset,
                     shape: Callable[[dict, dict], dict]):
        """The shared write path: validate, authorise, `prompt_registry.write` in one transaction, audit."""
        try:
            if not me():
                raise _fail(401, "authentication required")
            q = _query(request, query)
            ns = _namespace(q)
            body = await _body(request, allowed)
            fields = shape(body, q)
        except _Reply as r:
            return _bad(r.status, r.body["error"])
        done: dict = {}
        overridden: list = []

        def one(conn):
            snap, chain, workspace, asset = target(conn, request, name, ns, "manage")
            if _limited(me()):
                raise _fail(429, "too many prompt writes; try again in a minute")
            findings = _scan(fields)
            if findings:
                if not instance_settings.flag_on(pr.SECRET_OVERRIDE_SETTING):
                    raise _fail(422, "secret_in_prompt", count=len(findings), findings=findings,
                                hint="remove the key from the prompt (keep keys in a secrets store); an admin can "
                                     "allow such saves with the audited setting " + pr.SECRET_OVERRIDE_SETTING)
                overridden.extend(findings)
            out = pr.write(conn, snap, chain, workspace, asset, op, fields)
            if out.get("ok") is True and out.get("allowed") is not True:
                raise _fail(403, "forbidden")
            if out.get("ok") is not True:
                if op == "prompt_version" and out.get("error") in ("stale_base", "duplicate_version"):
                    same = _same_content(conn, snap, chain, workspace, asset, fields, out)
                    if same is not None:
                        done.update(same)
                        return {"ok": True, "prompt_id": asset, **same}
                raise _core_error(out)
            result = _answer(op, out, fields)
            done.update(result)
            if overridden:  # the author learns the save went through only because of the override
                result = {**result, "secret_scan": "overridden", "findings": overridden}
            return {"ok": True, "prompt_id": asset, **result}

        out = await run_in_threadpool(run, one, True)
        if out.status_code == 200 and overridden:
            kinds = ",".join(sorted({f["kind"] for f in overridden}))
            lines = ",".join(str(n) for n in sorted({f["line"] for f in overridden}))
            wheres = ",".join(sorted({f["where"] for f in overridden}))
            await record(request, "prompt_secret_scan_overridden", str(_asset_of(out)),
                         f"op={op} kinds={kinds} lines={lines} where={wheres} count={len(overridden)}")
        if out.status_code == 200 and done.get("created", True):
            detail = " ".join(f"{k}={done[k]}" for k in ("label", "version", "upto", "archived") if k in done)
            await record(request, "prompt_" + op.split("_", 1)[1], str(_asset_of(out)), detail)
        return out

    def _asset_of(out: Any) -> str:
        import json
        return json.loads(out.body).get("prompt_id", "")

    def _answer(op: str, out: dict, fields: dict) -> dict:
        if op == "prompt_version":
            v = out["version"]
            return {"version": v["number"], "version_id": v["id"], "created": True}
        if op == "prompt_archive":
            return {"archived": out["archived"], "upto": fields["upto"]}
        label = fields["label"]
        return {"label": label, "version": out["state"]["labels"][label]}

    def _same_content(conn: Any, snap: Any, chain: list, workspace: str, asset: str, fields: dict,
                      out: dict) -> Optional[dict]:
        """Idempotent by hash: for a stale `base`, ask the core again at the current head (nothing is stored). If the
        content is already a version the answer is that version (200, `created: false`); if it would be a new version
        the caller really is stale (None: 409). The state row is still locked by this transaction."""
        state = pr.read_state(conn, asset) or {}
        head = len(state.get("versions") or [])
        again = out if out.get("error") == "duplicate_version" else \
            pr.ask(snap, "prompt_version", chain, workspace, asset, state, **{**fields, "base": head})
        n = again.get("duplicate_of") if again.get("error") == "duplicate_version" else None  # the core's field
        if type(n) is not int:
            return None
        versions = state.get("versions") or []
        if not 1 <= n <= len(versions):
            return None
        return {"version": n, "version_id": versions[n - 1]["id"], "created": False}

    def _scan(fields: dict) -> list:
        """Secret findings of what this save would store (kinds, lines and where; never the value)."""
        import json
        out = []
        for where, text in (("template", fields.get("template")), ("label", fields.get("label")),
                            ("ref_label", fields.get("ref_label"))):
            for f in pr.secret_findings(text):
                out.append({**f, "where": where})
        if "params" in fields:  # each key and string value on its own: `field` names it, `line` is within that value
            for path, text in _param_strings(fields["params"]):
                for f in pr.secret_findings(text):
                    out.append({**f, "where": "params", "field": path[:200]})
        return out

    def _param_strings(v: Any, path: str = "") -> list:
        """(dotted path, text) of every key and string value in params, in input order (bounded: the body cap)."""
        items: list = []
        if isinstance(v, dict):
            for k, x in v.items():
                name = "[secret]" if pr.secret_findings(str(k)) else str(k)  # a key-shaped key is never echoed
                p = f"{path}.{name}" if path else name
                items.append((p, str(k)))
                items.extend(_param_strings(x, p))
        elif isinstance(v, list):
            for i, x in enumerate(v):
                items.extend(_param_strings(x, f"{path}[{i}]"))
        elif isinstance(v, str):
            items.append((path, v))
        return items

    def version_fields(body: dict, q: dict) -> dict:
        if "template" not in body and "content_hash" in body:  # a reference version (the core checks the mode)
            if not isinstance(body["content_hash"], str) or not isinstance(body.get("variables"), list):
                raise _fail(400, "content_hash must be text and variables a list")
            fields = {"content_hash": body["content_hash"], "variables": body["variables"], "base": _int(body, "base", 0)}
            if body.get("ref_label") is not None:
                if not isinstance(body["ref_label"], str):
                    raise _fail(400, "invalid ref_label")
                fields["ref_label"] = body["ref_label"]
            return fields
        template = body.get("template")
        if not isinstance(template, str):
            raise _fail(400, "template must be text")
        fields: dict = {"template": template, "base": _int(body, "base", 0)}
        for k in ("content_hash", "variables", "ref_label"):  # the core answers text_in_reference_mode / not_reference_mode
            if k in body:
                fields[k] = body[k]
        if "params" in body:
            if not isinstance(body["params"], dict):
                raise _fail(400, "params must be an object")
            fields["params"] = body["params"]
        return fields

    @app.post("/api/prompts/{name}/versions")
    async def prompt_add_version(name: str, request: Request):
        return await change(request, name, "prompt_version",
                            frozenset({"template", "params", "base", "content_hash", "variables", "ref_label"}),
                            frozenset({"namespace"}), version_fields)

    @app.put("/api/prompts/{name}/labels/{label}")
    async def prompt_set_label(name: str, label: str, request: Request):
        def fields(body: dict, q: dict) -> dict:
            if not 0 < len(label) <= LABEL_MAX:
                raise _fail(400, "invalid label")
            return {"label": label, "base": _int(body, "base", 0), "version": _int(body, "version", 1)}

        return await change(request, name, "prompt_label", frozenset({"version", "base"}), frozenset({"namespace"}),
                            fields)

    @app.post("/api/prompts/{name}/rollback")
    async def prompt_rollback(name: str, request: Request):
        def fields(body: dict, q: dict) -> dict:
            label = q.get("label")
            if not isinstance(label, str) or not 0 < len(label) <= LABEL_MAX:
                raise _fail(400, "label is required")
            return {"label": label, "base": _int(body, "base", 0), "to": _int(body, "to", 1)}

        return await change(request, name, "prompt_rollback", frozenset({"to", "base"}),
                            frozenset({"namespace", "label"}), fields)

    @app.post("/api/prompts/{name}/archive")
    async def prompt_archive(name: str, request: Request):
        """Move the oldest unlabelled versions (1..upto) to the append-only archive; the state keeps hash-only stubs."""
        def fields(body: dict, q: dict) -> dict:
            return {"upto": _int(body, "upto", 1), "base": _int(body, "base", 0)}

        return await change(request, name, "prompt_archive", frozenset({"upto", "base"}), frozenset({"namespace"}),
                            fields)
