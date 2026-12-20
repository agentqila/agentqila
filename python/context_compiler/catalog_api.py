"""Catalog (read) and Admin (write) routes for the C3 hierarchy. Registered by dashboard/server.py with one call
(register_routes); every route is in ROUTE_PERMISSIONS (the admin routes need `users`/`config`: admin-only). Decisions
are cc-catalog's; this module reads and writes rows. Errors are fixed messages (no driver text, which can carry the
DSN)."""
from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
from collections import OrderedDict
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store as store

logger = logging.getLogger("context_compiler.catalog_api")

MAX_BODY = 16 * 1024
MAX_RUNS_PER_CALL = 1000
MAX_PEOPLE = 500  # rows of /api/catalog/nodes/{id}/people
NODE_ID = re.compile(r"^(org|cat|ns)_[a-z0-9_]{1,44}$")
PRINCIPAL = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
GROUP_ID = re.compile(r"^grp_[0-9a-f]{16}$")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _grant_scope(scope: Any) -> bool:
    """A grant scope: a node id, or (contract 5) an asset id."""
    return isinstance(scope, str) and bool(NODE_ID.match(scope) or store.ASSET_ID.match(scope))


def _discoverable(conn, assets, can_manage):
    """Capability governance E1: drop hidden assets from a listing unless the reader manages the schema (Rust
    `discoverable`). Discovery only: calls are unaffected. Before the E1 migration nothing is hidden."""
    from context_compiler import governance
    hidden = store.hidden_assets(conn, [a["id"] for a in assets or ()])
    if not hidden:
        return assets
    return [a for a in assets if a["id"] not in hidden or governance.listed("hidden", bool(can_manage))]


def _bad(status: int, msg: str):
    from fastapi.responses import JSONResponse
    from context_compiler import workspace_mode
    code = workspace_mode.REASON_BY_ERROR.get(msg) if status == 404 else None  # a shared-only route says why
    if code is not None:
        return JSONResponse(status_code=status, content={"error": msg, "code": code, "reason": workspace_mode.refusal(code)["reason"]})
    return JSONResponse(status_code=status, content={"error": msg})


async def _json_body(request: Any):
    """(dict, None) or (None, error response): JSON object bodies of at most MAX_BODY bytes only."""
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return None, _bad(415, "Content-Type must be application/json")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            return None, _bad(413, "request body too large")
    try:
        body = json.loads(bytes(raw))
    except ValueError:
        return None, _bad(400, "invalid JSON body")
    return (body, None) if isinstance(body, dict) else (None, _bad(400, "body must be a JSON object"))


def _ok(content: Any):
    """A 200 JSON answer of plain JSON values (Rust's answers and store rows): the bytes FastAPI would send for the
    returned dict, without its per-value jsonable_encoder walk (about 11,000 values for a 1,000-schema tree)."""
    from fastapi.responses import JSONResponse
    return JSONResponse(content=content)


def _principal_dict() -> dict:
    from context_compiler.dashboard.access import current_principal
    return current_principal() or {}


class _ViewFacts:
    """Rust's answers for one (snapshot, principal, workspace): the filtered tree, its ids, `ws_visible(read)` and the
    `ws_decide` answers asked so far. Each is a pure function of the snapshot and the request sent to Rust, so the
    same principal facts on the same snapshot reuse them across requests (_ViewCache); read-only once built."""

    def __init__(self) -> None:
        self.tree: Any = None
        self.ids: Any = None
        self.readable: Any = None
        self.answers: dict = {}
        self.assets: dict = {}  # (asset, need) -> Rust's asset_decide answer
        self.granted: Any = None  # the assets readable on a grant on the asset itself, outside readable schemas


class _ViewCache:
    """_ViewFacts per (principal, principal2, workspace) on the current snapshot (cleared when the snapshot object
    changes, i.e. when cc_catalog_meta.version moves), at most MAX entries, least recently used dropped first.
    The key is the whole request Rust sees (role, grants, groups, memberships), so a changed grant is a new key."""

    MAX = 256

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snap: Any = None
        self._facts: OrderedDict = OrderedDict()

    def get(self, snap: Any, who: dict, who2: dict, workspace: str) -> _ViewFacts:
        key = json.dumps([who, who2, workspace], sort_keys=True, default=str)
        with self._lock:
            if self._snap is not snap:
                self._snap, self._facts = snap, OrderedDict()
            facts = self._facts.get(key)
            if facts is None:
                facts = self._facts[key] = _ViewFacts()
                while len(self._facts) > self.MAX:
                    self._facts.popitem(last=False)
            else:
                self._facts.move_to_end(key)
            return facts


class _WorkspaceView:
    """The catalog reads inside one workspace (shared mode, spec 7.3 `catalog`): the explorer tree keeps the
    namespaces `ws_visible(browse)` answers (at contract 5, which adds a schema holding an asset the principal has a
    grant on), the catalogs `ws_decide(browse)` allows (bound to the workspace) and the
    organization; `decide` and `effective` answer only for a node in that tree. Every decision is Rust's (reused
    from `facts` when the same principal asked on the same snapshot before)."""

    def __init__(self, snap: Any, who: dict, who2: dict, workspace: str, facts: Optional[_ViewFacts] = None):
        self.snap, self.who, self.who2, self.workspace = snap, who, who2, workspace
        self._facts = facts if facts is not None else _ViewFacts()

    def tree(self) -> list:
        f = self._facts
        if f.tree is None:
            ws = self.workspace
            # contract 5 (A3): a schema holding an asset the principal has a grant on shows too (names only)
            v5 = catalog.core_supports_assets()
            visible = catalog.ws_visible_v5 if v5 else catalog.ws_visible
            vis = set(visible(self.snap, self.who2, ws, None, "browse")["namespaces"]) if ws else set()
            nodes = catalog.tree_v5(self.snap, self.who2) if v5 else catalog.tree(self.snap, self.who)
            parents = {n.get("parent") for n in nodes if n.get("kind") == "namespace" and n["id"] in vis}
            keep = []
            for n in nodes:
                if n.get("kind") == "namespace":
                    ok = n["id"] in vis
                elif n.get("kind") == "catalog":  # the path to a visible schema, or a bound catalog Rust lets it browse
                    ok = n["id"] in parents or (bool(ws) and self.ws_answer(n["id"], "browse")["allowed"])
                else:
                    ok = True
                if ok:
                    keep.append(n)
            f.ids = frozenset(n["id"] for n in keep)
            f.tree = keep
        return f.tree

    def visible(self, node_id: str) -> bool:
        self.tree()
        return node_id in self._facts.ids

    def ws_answer(self, scope: str, need: str) -> dict:
        """Rust's full `ws_decide` answer for `scope` in the request's workspace (reused per snapshot and principal)."""
        key = (scope, need)
        answers = self._facts.answers
        if key not in answers:
            answers[key] = catalog.ws_decide(self.snap, self.who2, self.workspace, scope, need)
        return answers[key]

    def decide(self, scope: str, need: str) -> bool:
        return self.visible(scope) and bool(self.workspace) and self.ws_answer(scope, need)["allowed"]

    def asset_answer(self, asset: str, need: str) -> dict:
        """Rust's `asset_decide` answer for `asset` in the request's workspace (contract 5: the namespace's decision,
        or a grant on the asset itself; reused per snapshot and principal). A denial when there is no workspace."""
        key = (asset, need)
        answers = self._facts.assets
        if key not in answers:
            answers[key] = (catalog.asset_decide(self.snap, self.who2, self.workspace, asset, need) if self.workspace
                            else {"allowed": False, "reason": "missing_workspace", "effective": None})
        return answers[key]

    def schema_assets(self, namespace: str, need: str) -> list:
        """The asset ids of `namespace` Rust's `assets_visible` lets the principal `need` in the workspace (A4: every
        asset when the schema allows it, else those its own asset grants open); [] outside the tree."""
        if not self.visible(namespace) or not self.workspace:
            return []
        return list(catalog.assets_visible(self.snap, self.who2, self.workspace, namespace, need)["assets"])

    def granted_assets(self, conn: Any) -> list:
        """The assets the principal may `read` in the workspace on a grant on the asset itself, in schemas of the
        tree that are not readable as a whole: per such schema holding an asset it has a grant on (own or a group's),
        Rust's `assets_visible(read)`. Reused per snapshot and principal."""
        f = self._facts
        if f.granted is None:
            scopes = [g.get("scope") for g in self.who2.get("grants") or () if isinstance(g, dict)]
            homes = store.assets_namespaces(conn, [s for s in scopes if isinstance(s, str) and s.startswith("asset_")])
            readable = set(self.readable_namespaces())
            out: list = []
            for ns in sorted(set(homes.values()) - readable):
                out.extend(self.schema_assets(ns, "read"))
            f.granted = out
        return f.granted

    def access(self, scope: str) -> Optional[dict]:
        """`{allowed, reason}` of `ws_decide(browse)` (the binding cap applied); None outside the tree."""
        if not self.visible(scope) or not self.workspace:
            return None
        a = self.ws_answer(scope, "browse")
        return {"allowed": a["allowed"], "reason": a["reason"]}

    def effective(self, scope: str) -> Any:
        """`ws_decide(browse).effective` (R1's shape; a read-only binding caps it); None outside the tree."""
        if not self.visible(scope) or not self.workspace:
            return None
        eff = self.ws_answer(scope, "browse").get("effective")
        return {k: eff.get(k) for k in ("privilege", "source", "capped")} if isinstance(eff, dict) else None

    def readable_namespaces(self) -> list:
        """The schemas of the tree Rust lets every link `read` in the workspace (`ws_visible(read)`; Rust answers it
        as `ws_decide(read)` on each namespace, in one pass)."""
        if not self.workspace:
            return []
        f = self._facts
        if f.readable is None:
            ns = [n["id"] for n in self.tree() if n.get("kind") == "namespace"]
            vis = catalog.ws_visible(self.snap, self.who2, self.workspace, None, "read")
            if vis.get("all"):
                f.readable = ns
            else:
                keep = set(vis["namespaces"])
                f.readable = [n for n in ns if n in keep]
        return f.readable


#: The catalogs the request's derived scope shows (None: no narrowing). Set per request by `read` from X-CC-Catalog-Scope.
_ALLOWED: contextvars.ContextVar = contextvars.ContextVar("cc_catalog_allowed", default=None)
_SCOPE_INFO: contextvars.ContextVar = contextvars.ContextVar("cc_catalog_scope_info", default=None)
SCOPE_HEADER = "X-CC-Catalog-Scope"


def derive_scope(conn: Any, scope: str, nodes: list) -> dict:
    """The derived scope (Rust, cc-catalog scope_view): which catalogs `org`, `department:<id>` or `workspace:<id>` shows, from the
    workspace bindings and the workspace-to-department rows. Raises ValueError for a bad scope."""
    from context_compiler import _core
    cats = [n["id"] for n in nodes if n.get("kind") == "catalog"]
    binds = [[r[0], r[1]] for r in conn.execute("SELECT workspace_id, catalog_id FROM cc_workspace_bindings").fetchall()]
    try:
        wd = [[r[0], r[1]] for r in conn.execute("SELECT workspace_id, department_id FROM cc_workspace_departments").fetchall()]
    except Exception:  # noqa: BLE001 - no department table yet: a department then owns nothing
        conn.rollback()
        wd = []
    return json.loads(_core.catalog_scope(scope, json.dumps(cats), json.dumps(binds), json.dumps(wd)))


def _narrow(nodes: list) -> list:
    """The request's tree narrowed to its derived scope: the organization, the allowed catalogs and the namespaces below them."""
    allowed = _ALLOWED.get()
    if allowed is None:
        return nodes
    cat_ids = set(allowed)
    return [n for n in nodes if n.get("kind") == "org" or (n.get("kind") == "catalog" and n["id"] in cat_ids)
            or (n.get("kind") == "namespace" and n.get("parent") in cat_ids)]


def _tree(snap: Any, who: Any) -> list:
    return _narrow(who.tree() if isinstance(who, _WorkspaceView) else catalog.tree(snap, who))


def _decide(snap: Any, who: Any, scope: str, need: str) -> bool:
    if isinstance(who, _WorkspaceView):
        return who.decide(scope, need)
    return catalog.decide(snap, who, scope, need)["allowed"]


def _effective(snap: Any, who: Any, scope: str) -> Any:
    return who.effective(scope) if isinstance(who, _WorkspaceView) else catalog.effective(snap, who, scope)


def _scope_namespaces(snap: Any, who: Any, node: str):
    """(the schemas the caller may read under `node`, whether the answer is narrower than the organization, an error
    response or None). `node` empty or the organization is the whole readable set; a node the caller cannot see is 404."""
    from context_compiler import policy_store
    readable = _readable_namespaces(snap, who)
    if not node:
        return readable, False, None
    nodes = [{"id": n["id"], "parent": n.get("parent"), "name": n["name"]} for n in _tree(snap, who)]
    try:
        out = policy_store.level_view({"op": "scope", "nodes": nodes, "node": node})
    except RuntimeError as e:
        if str(e) == "unknown_node":
            return None, False, _bad(404, "no such node")
        raise
    keep = set(out["namespaces"])
    return [n for n in readable if n in keep], out["level"] != "org", None


def _access(snap: Any, who: Any, scope: str, need: str = "browse") -> Optional[dict]:
    """`{allowed, reason}`: in a workspace `ws_decide(need)` (binding cap applied), else R1's `decide(need)`."""
    if isinstance(who, _WorkspaceView):
        if need == "browse":
            return who.access(scope)
        if not who.visible(scope) or not who.workspace:
            return None
        a = who.ws_answer(scope, need)
    else:
        a = catalog.decide(snap, who, scope, need)
    return {"allowed": a["allowed"], "reason": a["reason"]}


def _readable_namespaces(snap: Any, who: Any) -> list:
    """The schemas of the request's tree whose contents Rust lets the principal read: `ws_visible(read)` in a
    workspace, `visible(org, read)` in local mode (and R1 shared reads)."""
    if isinstance(who, _WorkspaceView):
        return who.readable_namespaces()
    ns = [n["id"] for n in catalog.tree(snap, who) if n.get("kind") == "namespace"]
    vis = catalog.visible(snap, who, catalog.ORG_DEFAULT, "read")
    if vis.get("all"):
        return ns
    keep = set(vis["namespaces"])
    return [n for n in ns if n in keep]


def _governs(asset: dict) -> Optional[str]:
    """What a tool registration governs (slice 2 spec 4.1), as text: `<name>` or `mcp__<name>__*`; None otherwise."""
    if asset.get("kind") == "tool":
        return asset["name"]
    if asset.get("kind") == "mcp_server":
        return f"mcp__{asset['name']}__*"
    return None


def _epoch(conn: Any) -> Any:
    """`cc_auth_meta.epoch` as this transaction sees it; None before the workspace tables exist."""
    from context_compiler import workspace_store
    try:
        with conn.transaction():  # a savepoint: a missing table leaves the caller's transaction usable
            return workspace_store.current_epoch(conn)
    except Exception:
        return None


#: the audit actions a node's history shows; `resource_id` of each is the node (a grant: the node it is on)
HISTORY_ACTIONS = ("catalog_node_create", "catalog_node_rename", "catalog_node_delete", "catalog_runs_assign",
                   "catalog_budget_set", "catalog_grant_set", "catalog_grant_lower", "catalog_grant_revoke")
HISTORY_DEFAULT, HISTORY_MAX, HISTORY_RUN_IDS = 20, 50, 20
#: cc_audit_log has no index on resource_id (and the live database is not migrated for this): the scan is bounded by
#: the (timestamp) and (action, timestamp) indexes through this window instead
HISTORY_DAYS = 400
#: the only detail fields a history summary reads
_DETAIL_FIELDS = ("kind", "catalog", "principal", "privilege", "count", "monthly_usd")
_SYSTEM_ACTORS = ("", "system", "unknown")


def _clip(v: Any) -> str:
    return " ".join(str(v if v is not None else "").split())[:120]


def _parse_detail(text: Any) -> dict:
    """`key=value` pairs of an audit detail, keeping only the whitelisted keys; `name=` runs to the end."""
    text = text or ""
    name = None
    m = re.search(r"(?:^| )name=(.*)$", text, re.S)
    if m:
        name, text = m.group(1).strip(), text[:m.start()]
    out = {k: v for k, v in (t.split("=", 1) for t in text.split() if "=" in t) if k in _DETAIL_FIELDS}
    if name is not None:
        out["name"] = name[:120]
    return out


def _money(v: Any) -> str:
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return "a new amount"


def _summary(action: str, d: dict) -> str:
    kind = d.get("kind") or "node"
    who = d.get("principal") or "a principal"
    if action == "catalog_node_create":
        return f"Created the {kind}" + (f" \u201c{d['name']}\u201d" if d.get("name") else "")
    if action == "catalog_node_rename":
        return f"Renamed to \u201c{d.get('name', '')}\u201d"
    if action == "catalog_node_delete":
        return f"Deleted the {kind}"
    if action == "catalog_runs_assign":
        n = d.get("count", "")
        return f"Moved {n} run{'' if n == '1' else 's'} here" if n else "Moved runs here"
    if action == "catalog_budget_set":
        return f"Set the monthly budget to {_money(d.get('monthly_usd'))}"
    if action in ("catalog_grant_set", "catalog_grant_lower"):
        return f"Gave {who} {d.get('privilege', '?')} access"
    if action == "catalog_grant_revoke":
        return f"Removed access for {who}"
    return action


def _history_rows(conn: Any, node_id: str, limit: int) -> list:
    rows = conn.execute(
        "SELECT timestamp, actor, action, detail FROM cc_audit_log WHERE action = ANY(%s) AND resource_id = %s "
        "AND timestamp >= NOW() - make_interval(days => %s) ORDER BY timestamp DESC, id DESC LIMIT %s",
        (list(HISTORY_ACTIONS), node_id, HISTORY_DAYS, limit)).fetchall()
    out = []
    for ts, actor, action, detail in rows:
        d = _parse_detail(detail)
        a = (actor or "").strip()
        out.append({"at": ts.isoformat(), "actor": "the system" if a in _SYSTEM_ACTORS or a.startswith("system:") else a,
                    "action": action, "summary": _summary(action, d), "detail": d})
    return out


def _last_change(conn: Any, node_id: str) -> Optional[dict]:
    """The newest recorded change as `{actor, action, at, summary}`; None when auditing recorded none (or the audit
    table is unavailable)."""
    if not node_id.startswith(("cat_", "ns_")):
        return None
    try:
        rows = _history_rows(conn, node_id, 1)
    except Exception:
        conn.rollback()
        return None
    return {k: rows[0][k] for k in ("actor", "action", "at", "summary")} if rows else None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Any = None) -> None:
    """`audit(actor, action, resource, request, detail)` (async) records the writes that withdrew access."""
    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    def _workspace_ui() -> bool:
        from context_compiler import workspace_mode
        return workspace_mode.workspace_features(app)

    def cache():
        c = getattr(app.state, "catalog_cache", None)
        if c is None or c.mode != mode():
            c = app.state.catalog_cache = store.SnapshotCache(mode())
        return c

    def view_cache() -> _ViewCache:
        c = getattr(app.state, "catalog_view_cache", None)
        if c is None:
            c = app.state.catalog_view_cache = _ViewCache()
        return c

    def read(fn, request: Any = None):
        """Run fn(conn, snapshot, who) on a pooled connection; (result, None) or (None, error response). With the
        `request` of a tree or node read in shared mode, `who` is a _WorkspaceView: the reads see only the catalogs
        bound to the request's workspace (X-CC-Workspace, default ws_default) that Rust lets the principal browse."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        p = _principal_dict()
        try:
            with db._pool.connection() as conn:
                snap = cache().get(conn)
                if mode() == "shared":
                    from context_compiler.dashboard import scope
                    who, who2 = scope.principal_of(conn, p)
                    if request is not None:
                        ws = scope.request_workspace(request.headers)
                        who = _WorkspaceView(snap, who, who2, ws, view_cache().get(snap, who, who2, ws))
                else:
                    who = catalog.principal(p.get("sub", ""), p.get("role", ""),
                                            store.grants_for(conn, p.get("sub", "")))
                tok = _ALLOWED.set(None)
                itok = _SCOPE_INFO.set(None)
                try:
                    want = request.headers.get(SCOPE_HEADER) if request is not None else None
                    if want and (mode() == "shared" or _workspace_ui()):
                        # the derived level (workspace / department / organization): it only narrows what the caller already sees
                        info = derive_scope(conn, want, catalog.tree(snap, who) if not isinstance(who, _WorkspaceView) else who.tree())
                        _SCOPE_INFO.set(info)
                        if not info["all"]:
                            _ALLOWED.set(frozenset(info["catalogs"]))
                    out = fn(conn, snap, who)
                finally:
                    _ALLOWED.reset(tok)
                    _SCOPE_INFO.reset(itok)
                conn.rollback()
                return out, None
        except Exception as e:
            logger.warning("catalog read failed: %s", type(e).__name__)
            return None, _bad(503, "catalog read failed")

    def namespace_readable(ns: str) -> bool:
        """Rust's `read` decision on schema `ns` for the signed-in principal (local mode's Runs filter); False when
        unknown, not readable or the catalog cannot be read."""
        out, err = read(lambda conn, snap, who: _decide(snap, who, ns, "read"))
        return err is None and bool(out)

    app.state.namespace_readable = namespace_readable

    def write(fn, target=None, withdrew=None):
        """Run fn(conn, actor) in one transaction; (result, None) or (None, error response). With `target`, Rust must
        first allow `manage` on it (grants read per request): an unknown node is 404, a known one without manage 403.
        A `target` asset (an `asset_...` grant scope) needs `manage` on its schema; an unknown asset is 404.
        With a `withdrew` dict: when the write withdrew access (the auth epoch moved; slice 2 spec 7.1), wait for the
        proxy replicas after commit and put their counts in `withdrew["replicas"]`."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        if getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        p = _principal_dict()
        actor = p.get("sub", "unknown")
        try:
            with db._pool.connection() as conn:
                if target is not None and target.startswith("asset_"):
                    # an asset (contract 5 grant scope) is managed by whoever manages its schema
                    home = store.asset_namespace(conn, target)
                    if home is None:
                        conn.rollback()
                        return None, _bad(404, "no such node")
                    target = home
                if target is not None:
                    snap = cache().get(conn)
                    who = catalog.principal(p.get("sub", ""), p.get("role", ""), store.grants_for(conn, p.get("sub", "")))
                    if not catalog.decide(snap, who, target, "manage")["allowed"]:
                        conn.rollback()
                        known = any(n["id"] == target for n in catalog.tree(snap, who))
                        return None, (_bad(403, "manage privilege required") if known else _bad(404, "no such node"))
                before = _epoch(conn) if withdrew is not None else None
                out = fn(conn, actor)
                after = _epoch(conn) if withdrew is not None else None
                conn.commit()
        except store.ConnectorOwned:  # before CatalogWriteError, its base: a connector's catalog is its mirror
            return None, _bad(409, "connector_owned")
        except store.GovernanceEditRefused as e:  # Rust's stable reason code (E1)
            return None, _bad(409, str(e))
        except store.CatalogWriteError as e:
            return None, _bad(400, str(e))
        except Exception as e:
            logger.warning("catalog write failed: %s", type(e).__name__)
            return None, _bad(503, "catalog write failed")
        if withdrew is not None and after is not None and after != before:
            from context_compiler import identity
            try:
                withdrew["replicas"] = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                withdrew["replicas"] = {"acked": 0, "pending": -1}
        return out, None

    async def record(request: Any, action: str, resource: str, detail: str) -> None:
        """One best-effort audit row for a catalog write that succeeded (the history of a node reads these)."""
        if audit is not None:
            try:
                await audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request, detail[:1000])
            except Exception:
                pass  # auditing never breaks a request

    async def answer(request: Any, withdrew: dict, action: str, resource: str, detail: str, body: dict,
                     plain: Optional[str] = None) -> dict:
        """The write's answer; when it withdrew access, `replicas` and one audit row with the counts. With `plain`,
        a write that withdrew nothing still leaves one row under that action (no replica counts)."""
        replicas = withdrew.get("replicas")
        if replicas is None:
            if plain:
                await record(request, plain, resource, detail)
            return body
        if audit is not None:
            try:
                await audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request,
                            f"{detail} acked={replicas['acked']} pending={replicas['pending']}"[:1000])
            except Exception:
                pass  # auditing never breaks a request
        return {**body, "replicas": replicas}

    # ── Catalog (read) ──

    @app.get("/api/catalog/context")
    def catalog_context():
        p = _principal_dict()
        from context_compiler import workspace_mode
        from context_compiler import instance_settings as _iset
        from context_compiler import features as _features  # the Feature Map (Rust) decides each flag; values are unchanged
        shared = mode() != "local"
        base = {"modern_ui": _features.flag_on("modern_ui", shared), "widget_dashboards": _features.flag_on("widget_dashboards", shared), "judges_rules": _features.flag_on("judges_rules", shared), "role_views": _features.flag_on("role_views", shared), "enforcement_coverage": _features.flag_on("enforcement_coverage", shared), "mode": mode(), "user": p.get("sub"), "role": p.get("role"), "default_scope": catalog.ORG_DEFAULT,
                "scope_header": "X-CC-Scope", "workspace_ui": workspace_mode.workspace_features(app)}
        if mode() == "local":
            return {**base, "org_wide": True}
        def org_facts(conn, snap, who):
            row = conn.execute("SELECT name FROM cc_organizations WHERE org_id = %s", (catalog.ORG_DEFAULT,)).fetchone()
            allowed = catalog.decide(snap, who, catalog.ORG_DEFAULT, "read")["allowed"]
            dept_admin = False
            if not allowed:  # a department admin (a delegation): the pages that roll up by level open for them (S5)
                from context_compiler import delegation
                try:
                    dept_admin = bool(delegation.delegated_scopes(conn, str(p.get("sub") or "")).get("department_admin"))
                except Exception:  # noqa: BLE001 - no delegation table yet: not a department admin
                    conn.rollback()
            return allowed, (row[0] if row else ""), dept_admin

        out, err = read(org_facts)
        # `org_name`: the organization's own name (editable on the Organization tree page); the seed placeholder is sent as it is and the
        # dashboard shows "Your organization" for it (ds/orgTree.js orgLabel)
        return {**base, "org_wide": bool(out[0]) if err is None else False, "org_name": out[1] if err is None else "",
                "department_admin": bool(out[2]) if err is None else False}

    @app.get("/api/catalog/tree")
    def catalog_tree(request: Request):
        def tree_and_scope(conn, snap, who):
            nodes = _tree(snap, who)
            info = _SCOPE_INFO.get()
            if info is None:
                return nodes, None
            kinds = [n.get("kind") for n in nodes]
            names = {}
            try:
                names = {r[0]: r[1] for r in conn.execute("SELECT workspace_id, name FROM cc_workspaces").fetchall()}
                if info["level"] == "department":
                    names[info["id"]] = (conn.execute("SELECT name FROM cc_departments WHERE department_id = %s", (info["id"],)).fetchone() or [info["id"]])[0]
            except Exception:  # noqa: BLE001 - names are decoration
                conn.rollback()
            dept = None
            if info["level"] == "workspace":
                try:
                    row = conn.execute("SELECT d.department_id, d.name FROM cc_workspace_departments w JOIN cc_departments d ON d.department_id = w.department_id "
                                       "WHERE w.workspace_id = %s", (info["id"],)).fetchone()
                    dept = {"id": row[0], "name": row[1]} if row else None
                except Exception:  # noqa: BLE001
                    conn.rollback()
            return nodes, {"level": info["level"], "id": info["id"], "name": names.get(info["id"]) if info["id"] else None, "department": dept,
                           "workspaces": info["workspaces"], "rule": info["rule"],
                           "counts": {"catalogs": kinds.count("catalog"), "namespaces": kinds.count("namespace")}}

        out, err = read(tree_and_scope, request)
        return err or _ok({"mode": mode(), "nodes": out[0], "scope": out[1]})

    @app.get("/api/catalog/nodes/{node_id}")
    def catalog_node(node_id: str, request: Request):
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")

        def one(conn, snap, who):
            nodes = {n["id"]: n for n in _tree(snap, who)}
            node = nodes.get(node_id)
            if node is None:
                return None
            path, cur = [], node
            while cur is not None:
                path.insert(0, {"id": cur["id"], "name": cur["name"], "kind": cur["kind"]})
                cur = nodes.get(cur["parent"]) if cur.get("parent") else None
            readable = _decide(snap, who, node_id, "read")
            children = [n for n in nodes.values() if n.get("parent") == node_id]
            out = {"node": node, "path": path, "children": children, "readable": readable,
                   "effective": _effective(snap, who, node_id), "summary": None, "assets": None,
                   # slice 3 (spec 5.2), additive: Rust's manage and browse answers on this node
                   "can_manage": _decide(snap, who, node_id, "manage"), "access": _access(snap, who, node_id),
                   "child_summaries": None, "mirror": None, "asset_mirrors": {},
                   "created": store.node_created(conn, node_id),
                   "last_change": _last_change(conn, node_id)}
            ws = who.workspace if isinstance(who, _WorkspaceView) else None  # runs and spend of this workspace only
            if readable and node["kind"] == "namespace":
                out["summary"] = store.namespace_summary(conn, [node_id], ws)[node_id]
                out["assets"] = _discoverable(conn, store.assets_in(conn, node_id), out["can_manage"])
            elif node["kind"] == "namespace":
                # contract 5 (A4): a schema not readable as a whole lists only the assets the principal's own grants
                # on them open (Rust's assets_visible); no totals (they would count the rest of the schema)
                if isinstance(who, _WorkspaceView) and catalog.core_supports_assets():
                    keep = set(who.schema_assets(node_id, "read"))
                    if keep:
                        out["assets"] = _discoverable(
                            conn, [a for a in store.assets_in(conn, node_id) if a["id"] in keep], out["can_manage"])
            else:
                # the schemas below Rust answers readable; one summary call serves the totals (a readable node, as
                # R1) and slice 3's per-schema rows (also on a node only browsable, e.g. the organization inside a
                # workspace, whose catalogs the explorer lists)
                # (in a workspace, Rust's one-pass ws_visible(read): its answer is ws_decide(read) per namespace)
                readable_ns = set(who.readable_namespaces()) if isinstance(who, _WorkspaceView) else None
                below = [n["id"] for n in nodes.values() if n["kind"] == "namespace"
                         and node_id in (n.get("parent"), nodes.get(n.get("parent"), {}).get("parent"))
                         and (n["id"] in readable_ns if readable_ns is not None else _decide(snap, who, n["id"], "read"))]
                sums = store.namespace_summary(conn, below, ws)
                if readable:
                    out["summary"] = {"namespaces": len(below), "runs": sum(s["runs"] for s in sums.values()),
                                      "month_usd": round(sum(s["month_usd"] for s in sums.values()), 6)}
                out["child_summaries"] = {n: {"assets": sum(s["assets"].values()), "runs": s["runs"],
                                              "month_usd": s["month_usd"]} for n, s in sums.items()}
            # the Databricks mirror's facts about this node and, when its assets are listed, about them (read-only)
            ids = [node_id] + [a["id"] for a in out["assets"] or []]
            info = store.mirror_info(conn, ids)
            out["mirror"] = info.pop(node_id, None)
            out["asset_mirrors"] = info
            return out

        out, err = read(one, request)
        if err:
            return err
        return _ok(out) if out is not None else _bad(404, "no such node, or it is not visible to you")

    @app.get("/api/catalog/nodes/{node_id}/home")
    def catalog_node_home(node_id: str, request: Request):
        """The extra figures of a level home (catalog, schema, organization): the daily spend (14 days) of the runs in the
        schemas the principal may read below the node (or the schema itself), those schemas' monthly budgets and the guard's warnings and blocks of the last 7 days on those
        runs (store.guard_rollup, each count with the run ids behind it).
        Same visibility as node detail: not in the request's tree, or not readable, is a 404 / empty answer."""
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")

        def one(conn, snap, who):
            nodes = {n["id"]: n for n in _tree(snap, who)}
            node = nodes.get(node_id)
            if node is None:
                return None
            if not _decide(snap, who, node_id, "read"):
                return {"readable": False, "spend_daily": [], "budgets": {}, "guard": None}
            ws = who.workspace if isinstance(who, _WorkspaceView) else None
            if node["kind"] == "namespace":
                ids = [node_id]
            else:
                readable_ns = set(who.readable_namespaces()) if isinstance(who, _WorkspaceView) else None
                ids = [n["id"] for n in nodes.values() if n["kind"] == "namespace"
                       and node_id in (n.get("parent"), nodes.get(n.get("parent"), {}).get("parent"))
                       and (n["id"] in readable_ns if readable_ns is not None else _decide(snap, who, n["id"], "read"))]
            return {"readable": True, "spend_daily": store.spend_series(conn, ids, ws, 14),
                    "budgets": store.budgets_of(conn, ids),
                    "guard": store.guard_rollup(conn, ids, ws, 7)}

        out, err = read(one, request)
        if err:
            return err
        return _ok(out) if out is not None else _bad(404, "no such node, or it is not visible to you")

    @app.get("/api/catalog/assets/{asset_id}")
    def catalog_asset(asset_id: str, request: Request):
        """One asset, visible iff its schema is in the request's tree and Rust allows `read` on it (in a workspace,
        contract 5's `asset_decide(read)`: the schema's decision, or a grant on the asset itself; `effective` and
        `access` are that answer's); every other case (missing, foreign, unbound, browse-only) is the same 404."""
        if not store.ASSET_ID.match(asset_id):
            return _bad(400, "invalid asset id")

        def one(conn, snap, who):
            asset = store.asset_get(conn, asset_id)
            if asset is None:
                return None
            ns = asset["namespace_id"]
            nodes = {n["id"]: n for n in _tree(snap, who)}
            if ns not in nodes:
                return None
            if isinstance(who, _WorkspaceView) and catalog.core_supports_assets():
                # contract 5 (A1): Rust's asset_decide(read): the schema's decision, or a grant on this asset itself
                a = who.asset_answer(asset_id, "read")
                if not a["allowed"]:
                    return None
                eff = a.get("effective")
                effective = ({k: eff.get(k) for k in ("privilege", "source", "capped")} if isinstance(eff, dict)
                             else None)
                access = {"allowed": a["allowed"], "reason": a["reason"]}
            elif _decide(snap, who, ns, "read"):
                effective, access = _effective(snap, who, ns), _access(snap, who, ns, "read")
            else:
                return None
            path, cur = [], nodes[ns]
            while cur is not None:
                path.insert(0, {"id": cur["id"], "name": cur["name"], "kind": cur["kind"]})
                cur = nodes.get(cur["parent"]) if cur.get("parent") else None
            out = {"asset": asset, "path": path, "effective": effective,
                   "access": access, "can_manage": _decide(snap, who, ns, "manage"),
                   "governs": _governs(asset), "tool_access": None,
                   "mirror": store.mirror_info(conn, [asset_id]).get(asset_id), "where": None}
            if isinstance(who, _WorkspaceView) and len(path) > 1 and path[1]["kind"] == "catalog":
                out["where"] = _where(conn, snap, who, path[1]["id"])
            if isinstance(who, _WorkspaceView) and asset["kind"] in store.TOOL_KINDS:
                out["tool_access"] = _tool_access(conn, who, asset)
            return out

        out, err = read(one, request)
        if err:
            return err
        return out if out is not None else _bad(404, "no such asset, or it is not visible to you")

    def _where(conn, snap, who: _WorkspaceView, catalog_id: str) -> list:
        """S1 (ownership view): the workspaces the asset's catalog is bound to, as Rust's `catalog_where` lets the
        caller see them (an org admin: every binding; anyone else: at most the request's own workspace), with the
        binding's `bound_by` / `bound_at`. Never another workspace for a member."""
        from context_compiler import workspace_store
        seen = catalog.catalog_where(snap, who.who2, who.workspace, catalog_id)
        audit = workspace_store.binding_details(conn, catalog_id) if seen else {}
        return [{"workspace_id": w["workspace"], "name": w["name"], "status": w["status"], "access": w["access"],
                 **audit.get(w["workspace"], {"bound_by": None, "bound_at": None})} for w in seen]

    def _tool_access(conn, who: _WorkspaceView, asset: dict) -> Optional[dict]:
        """Slice 2's verdict for a `tool` / `mcp_server` asset in the request's workspace, as `GET /api/w/{ws}/tools`
        answers it and the proxy's tool gate decides it: Rust's `tool_filter` / `server_filter` at contract 5 (a grant
        on the registration's asset counts) on the caller's chain over the tool snapshot. None
        for a registration that governs nothing (`skipped`), which that route does not list either."""
        from context_compiler import tool_access_api
        c = getattr(app.state, "tool_snapshot_cache", None)
        if c is None or c.mode != mode():
            c = app.state.tool_snapshot_cache = tool_access_api._ToolSnapshotCache(mode())
        tsnap = c.get(conn)[0]
        if asset["id"] in set(catalog.skipped(tsnap)):
            return None
        row = {"asset_id": asset["id"], "kind": asset["kind"], "name": asset["name"], "catalog_id": None,
               "catalog": None, "namespace_id": asset["namespace_id"], "namespace": None}
        v = tool_access_api.verdicts(tsnap, who.who2, who.workspace, [row])[0]
        return {"verdict": v["verdict"], "chain_failed": v["chain_failed"]}

    @app.get("/api/catalog/search")
    def catalog_search(request: Request, q: str = "", kind: str = "", limit: str = "20"):
        """Node names over the request's tree; asset names and descriptions over the schemas Rust answers readable
        and, in a workspace, the assets Rust's `assets_visible(read)` opens on a grant on the asset itself. The query
        is never logged or echoed (nor is any other parameter: `limit` is parsed here, so a bad value is this route's
        fixed 400, not the framework's 422 that echoes the input)."""
        q = q.strip()
        if not 2 <= len(q) <= 64:
            return _bad(400, "q must be 2-64 characters")
        if kind and kind not in store.ASSET_KINDS:
            return _bad(400, "unknown asset kind")
        if not re.fullmatch(r"[0-9]{1,2}", limit) or not 1 <= int(limit) <= 50:
            return _bad(400, "limit must be 1-50")
        limit = int(limit)

        def find(conn, snap, who):
            nodes = _tree(snap, who)
            byid = {n["id"]: n for n in nodes}
            low = q.lower()
            hits = [{"id": n["id"], "name": n["name"], "kind": n["kind"], "parent": n.get("parent")}
                    for n in nodes if low in str(n.get("name", "")).lower()] if not kind else []
            # contract 5: also the assets Rust lets the principal read on a grant on the asset itself
            granted = (who.granted_assets(conn) if isinstance(who, _WorkspaceView) and catalog.core_supports_assets()
                       else [])
            assets, truncated = store.search_assets(conn, _readable_namespaces(snap, who), q, kind or None, limit,
                                                    granted)
            assets = [a for a in assets if store.ASSET_ID.match(a["id"])]  # the ids asset detail answers
            for a in assets:
                ns = byid.get(a["namespace_id"], {})
                cat = byid.get(ns.get("parent"), {})
                a["catalog_id"] = cat.get("id")
                a["path"] = f"{cat.get('name', '')} \u203a {ns.get('name', '')}"
            return {"nodes": hits[:limit], "assets": assets, "truncated": truncated or len(hits) > limit}

        out, err = read(find, request)
        return err or _ok(out)

    @app.get("/api/catalog/nodes/{node_id}/grants")
    def catalog_node_grants(node_id: str, request: Request):
        """The grants on a node and its ancestors (the Permissions tab). The node must be in the request's tree
        (else 404, as node detail) and Rust must allow `manage` on it (else 403)."""
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")

        def rows(conn, snap, who):
            nodes = {n["id"]: n for n in _tree(snap, who)}
            if node_id not in nodes:
                return None
            if not _decide(snap, who, node_id, "manage"):
                return False
            chain, cur = [], nodes[node_id]
            while cur is not None:
                chain.append(cur["id"])
                cur = nodes.get(cur["parent"]) if cur.get("parent") else None
            depth = {sid: -i for i, sid in enumerate(chain)}  # organization first, the node itself last
            out = []
            for g in sorted(store.grants_on(conn, chain), key=lambda g: (depth.get(g["scope"], 0), g["principal"])):
                held = nodes.get(g["scope"], {})
                out.append({"principal": g["principal"], "principal_kind": g["principal_kind"], "scope": g["scope"],
                            "scope_name": held.get("name"), "scope_kind": held.get("kind"),
                            "privilege": g["privilege"], "granted_by": g["granted_by"],
                            "granted_at": g["granted_at"], "inherited": g["scope"] != node_id})
            return {"grants": out}

        out, err = read(rows, request)
        if err:
            return err
        if out is None:
            return _bad(404, "no such node, or it is not visible to you")
        return out if out is not False else _bad(403, "manage privilege required")

    @app.get("/api/catalog/nodes/{node_id}/history")
    def catalog_node_history(node_id: str, request: Request, limit: int = HISTORY_DEFAULT):
        """The recorded changes to a catalog or namespace, newest first: `{"history": [{at, actor, action, summary,
        detail}]}`, read from the audit log (`resource_id` = the node) within the last HISTORY_DAYS days. Same gate as
        /grants: the node is in the request's tree (else 404) and Rust allows `manage` on it (else 403)."""
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")
        limit = max(1, min(limit, HISTORY_MAX))

        def rows(conn, snap, who):
            if node_id not in {n["id"] for n in _tree(snap, who)}:
                return None
            if not _decide(snap, who, node_id, "manage"):
                return False
            return {"history": _history_rows(conn, node_id, limit)}

        out, err = read(rows, request)
        if err:
            return err
        if out is None:
            return _bad(404, "no such node, or it is not visible to you")
        return out if out is not False else _bad(403, "manage privilege required")

    @app.get("/api/catalog/nodes/{node_id}/people")
    def catalog_node_people(node_id: str, request: Request):
        """Everyone who can reach a node and why: `{"people": [{principal, kind, name, role, level, source, active,
        capped, also}], "truncated"}`. Local mode lists every dashboard account; shared mode every user principal plus
        the groups and applications holding a grant on the node or above it, and custom-role assignments. The level
        and its source are Rust's `effective` for that principal (this module only labels it). Same gate as /grants:
        the node is in the request's tree (else 404) and Rust allows `manage` on it (else 403)."""
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")

        def rows(conn, snap, who):
            nodes = {n["id"]: n for n in _tree(snap, who)}
            if node_id not in nodes:
                return None
            if not _decide(snap, who, node_id, "manage"):
                return False
            chain, cur = [], nodes[node_id]
            while cur is not None:
                chain.append(cur["id"])
                cur = nodes.get(cur["parent"]) if cur.get("parent") else None
            name_of = lambda i: (nodes.get(i) or {}).get("name") or i  # noqa: E731
            grants = store.grants_on(conn, chain)
            held: dict = {}
            for g in grants:
                held.setdefault(g["principal"], []).append(g)
            accounts = {u["username"]: u for u in app.state.users.list_users()}
            shared = mode() == "shared"
            cands: dict = {}  # principal id -> {kind, name, role, active}
            if shared:
                from context_compiler import workspace_store
                for p in workspace_store.list_principals(conn):
                    acct = accounts.get(p["id"])
                    cands[p["id"]] = {"kind": p["kind"], "name": p["name"] or p["id"], "active": p["status"] == "active",
                                      "role": acct["role"] if acct else ""}
            else:
                for u in accounts.values():
                    cands[u["username"]] = {"kind": "user", "name": u["username"], "role": u["role"],
                                            "active": bool(u["active"])}
            for pid, gl in held.items():  # a grantee with no account or principal row still reaches the node
                cands.setdefault(pid, {"kind": gl[0].get("principal_kind") or "user", "name": pid, "role": "",
                                       "active": True})
            assigned: dict = {}
            if shared:
                try:
                    from context_compiler import custom_role_store
                    for a in custom_role_store.list_assignments(conn, catalog.ORG_DEFAULT):
                        if a["node_id"] in chain:
                            assigned.setdefault(a["principal_id"], []).append(a)
                            cands.setdefault(a["principal_id"], {"kind": a.get("principal_kind") or "user",
                                                                 "name": a["principal_name"], "role": "", "active": True})
                except Exception:
                    logger.warning("custom-role assignments not listed")
            rank = ["browse", "read", "content", "manage"]
            out = []
            for pid, c in cands.items():
                kind = {"user": "person", "group": "group"}.get(c["kind"], "application")
                level, source, capped = "none", "", False
                if not c["active"]:
                    source = "Account disabled"
                elif c["kind"] == "user":
                    if shared:
                        from context_compiler.dashboard import scope
                        p1, _ = scope.principal_of(conn, {"sub": pid, "role": c["role"]})
                    else:
                        p1 = catalog.principal(pid, c["role"], store.grants_for(conn, pid))
                    eff = catalog.effective(snap, p1, node_id)
                    if eff and eff.get("privilege"):
                        level, capped = eff["privilege"], bool(eff.get("capped"))
                        src = eff.get("source") or {}
                        if src.get("kind") == "grant":
                            source = "Granted here" if src.get("on") == node_id else f"Inherited from {name_of(src.get('on'))}"
                        else:  # local_mode or role_admin: the account's organization role
                            source = f"Org role {c['role']}"
                elif held.get(pid):  # a group or application reaches only through its grants (members' roles may cap it)
                    best = max(held[pid], key=lambda g: rank.index(g["privilege"]) if g["privilege"] in rank else -1)
                    level = best["privilege"]
                    source = "Granted here" if best["scope"] == node_id else f"Inherited from {name_of(best['scope'])}"
                also = [f"Custom role {a['role_name']}" + ("" if a["node_id"] == node_id else f" on {a['node_name']}")
                        for a in assigned.get(pid, [])]
                if level == "none" and c["active"]:
                    if not also:
                        continue  # no way in: not "people with access"
                    level, source = "custom", also.pop(0)
                out.append({"principal": pid, "kind": kind, "name": c["name"], "role": c["role"] or None, "level": level,
                            "source": source, "active": c["active"], "capped": capped, "also": also})
            order = {"manage": 0, "content": 1, "read": 2, "browse": 3, "custom": 4, "none": 5}
            out.sort(key=lambda r: (not r["active"], order.get(r["level"], 6), r["name"].lower(), r["principal"]))
            return {"people": out[:MAX_PEOPLE], "truncated": len(out) > MAX_PEOPLE}

        out, err = read(rows, request)
        if err:
            return err
        if out is None:
            return _bad(404, "no such node, or it is not visible to you")
        return _ok(out) if out is not False else _bad(403, "manage privilege required")

    @app.get("/api/catalog/effective/{node_id}")
    def catalog_effective(node_id: str, request: Request):
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")
        out, err = read(lambda conn, snap, who: _effective(snap, who, node_id), request)
        return err or {"node_id": node_id, "effective": out}

    # ── Admin (write; admin-only permissions) ──

    @app.get("/api/admin/catalog/grants")
    def admin_grants(scope: str = ""):
        if scope and not _grant_scope(scope):
            return _bad(400, "invalid scope")
        out, err = read(lambda conn, snap, who: store.list_grants(conn, scope or None))
        return err or {"grants": out}

    @app.put("/api/admin/catalog/grants")
    async def admin_set_grant(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        principal, scope, privilege = body.get("principal"), body.get("scope"), body.get("privilege")
        if not isinstance(principal, str) or not PRINCIPAL.match(principal):
            return _bad(400, "invalid principal")
        if not _grant_scope(scope):
            return _bad(400, "invalid scope")
        is_user = app.state.users.get_user(principal) is not None
        if not is_user and not GROUP_ID.match(principal):
            return _bad(400, "no such user")

        def grant(c, actor):  # R2: a group id is a principal too (its members get its grants)
            if not is_user and c.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s AND kind = 'group'",
                                         (principal,)).fetchone() is None:
                raise store.CatalogWriteError("no such user or group")
            return store.set_grant(c, principal, scope, privilege, actor)

        withdrew: dict = {}
        out, err = await run_in_threadpool(write, grant, scope, withdrew)
        if err:
            return err
        return await answer(request, withdrew, "catalog_grant_lower", scope, f"principal={principal} privilege="
                            f"{privilege if privilege in catalog.PRIVILEGES else '?'}", {"ok": True},
                            plain="catalog_grant_set")

    @app.delete("/api/admin/catalog/grants")
    async def admin_revoke_grant(request: Request, principal: str = "", scope: str = ""):
        if not PRINCIPAL.match(principal) or not _grant_scope(scope):
            return _bad(400, "give principal and scope")
        withdrew: dict = {}
        out, err = await run_in_threadpool(write, lambda c, actor: store.revoke_grant(c, principal, scope), scope,
                                           withdrew)
        if err:
            return err
        return await answer(request, withdrew, "catalog_grant_revoke", scope, f"principal={principal}",
                            {"ok": True, "revoked": bool(out)}, plain="catalog_grant_revoke" if out else None)

    @app.post("/api/admin/catalog/catalogs")
    async def admin_create_catalog(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        out, err = await run_in_threadpool(write, lambda c, actor: store.create_catalog(c, body.get("name"), actor),
                                         catalog.ORG_DEFAULT)
        if err:
            return err
        await record(request, "catalog_node_create", out, f"kind=catalog name={_clip(body.get('name'))}")
        return {"ok": True, "id": out}

    @app.post("/api/admin/catalog/namespaces")
    async def admin_create_namespace(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        cid = body.get("catalog_id")
        if not isinstance(cid, str) or not cid.startswith("cat_") or not NODE_ID.match(cid):
            return _bad(400, "invalid catalog_id")
        out, err = await run_in_threadpool(write, lambda c, actor: store.create_namespace(c, cid, body.get("name"), actor), cid)
        if err:
            return err
        await record(request, "catalog_node_create", out, f"kind=namespace catalog={cid} name={_clip(body.get('name'))}")
        return {"ok": True, "id": out}

    @app.put("/api/admin/catalog/nodes/{node_id}/name")
    async def admin_rename(node_id: str, request: Request):
        if not NODE_ID.match(node_id):
            return _bad(400, "invalid node id")
        body, err = await _json_body(request)
        if err:
            return err
        out, err = await run_in_threadpool(write, lambda c, actor: store.rename(c, node_id, body.get("name")), node_id)
        if err:
            return err
        if not out:
            return _bad(404, "no such node")
        await record(request, "catalog_node_rename", node_id, f"name={_clip(body.get('name'))}")
        return {"ok": True}

    @app.delete("/api/admin/catalog/nodes/{node_id}")
    async def admin_delete_node(node_id: str, request: Request):
        """Delete an empty catalog or namespace. Body `{"confirm": "<its exact name>"}`. Needs `manage` on the node
        (write's target check). 403 `system_node` (default / legacy homes), 404 no such node, 422 `confirm_mismatch`,
        409 `not_empty` with `counts` (runs, assets, grants, child_namespaces, bindings), 409 `connector_owned`."""
        from fastapi.responses import JSONResponse
        if not NODE_ID.match(node_id) or not node_id.startswith(("cat_", "ns_")):
            return _bad(400, "invalid node id")
        body, err = await _json_body(request)
        if err:
            return err
        out, err = await run_in_threadpool(write, lambda c, actor: store.delete_node(
            c, node_id, body.get("confirm"), actor), node_id)
        if err:
            return err
        refused = out.get("refused")
        if refused:
            status = {"not_found": 404, "system_node": 403, "confirm_mismatch": 422, "not_empty": 409}[refused]
            return JSONResponse(status_code=status, content={
                "error": refused, **({"counts": out["counts"]} if "counts" in out else {})})
        await record(request, "catalog_node_delete", node_id, f"kind={out['kind']} name={out['name']}")
        return {"ok": True, **out}

    @app.post("/api/admin/catalog/namespaces/{namespace_id}/runs")
    async def admin_assign_runs(namespace_id: str, request: Request):
        if not namespace_id.startswith("ns_") or not NODE_ID.match(namespace_id):
            return _bad(400, "invalid namespace id")
        body, err = await _json_body(request)
        if err:
            return err
        ids = body.get("run_ids")
        if (not isinstance(ids, list) or not ids or len(ids) > MAX_RUNS_PER_CALL
                or not all(isinstance(i, str) and UUID.match(i.lower()) for i in ids)):
            return _bad(400, f"run_ids must be 1-{MAX_RUNS_PER_CALL} run ids")
        out, err = await run_in_threadpool(write, lambda c, actor: store.assign_runs(
            c, namespace_id, [i.lower() for i in ids], actor), namespace_id)
        if err:
            return err
        ids = [i.lower() for i in ids]
        await record(request, "catalog_runs_assign", namespace_id,
                     f"count={len(ids)} run_ids={','.join(ids[:HISTORY_RUN_IDS])}")
        return {"ok": True, "assigned": out}

    @app.put("/api/admin/catalog/namespaces/{namespace_id}/budget")
    async def admin_set_budget(namespace_id: str, request: Request):
        if not namespace_id.startswith("ns_") or not NODE_ID.match(namespace_id):
            return _bad(400, "invalid namespace id")
        body, err = await _json_body(request)
        if err:
            return err
        usd = body.get("monthly_usd")
        if isinstance(usd, bool):
            return _bad(400, "monthly_usd must be a number >= 0")
        out, err = await run_in_threadpool(write, lambda c, actor: store.set_budget(c, namespace_id, usd, actor), namespace_id)
        if err:
            return err
        await record(request, "catalog_budget_set", namespace_id, f"monthly_usd={float(usd)}")
        return {"ok": True}

    @app.patch("/api/admin/catalog/assets/{asset_id}/governance")
    async def admin_asset_governance(asset_id: str, request: Request):
        """Capability governance E1: change an asset's status, environment, risk class, visibility or owner with a
        required `reason`. Needs `manage` on the asset's schema (write's target check); Rust validates the edit
        (catalog_store.edit_asset_governance); every change is audited before it applies and the catalog version
        moves in the same transaction. 409 with Rust's reason when refused; 409 `governance_not_migrated` before the
        migration."""
        if not store.ASSET_ID.match(asset_id):
            return _bad(400, "invalid asset id")
        body, err = await _json_body(request)
        if err:
            return err
        out, err = await run_in_threadpool(
            write, lambda c, actor: store.edit_asset_governance(c, asset_id, body, actor), asset_id)
        if err:
            return err
        if audit is not None:
            try:
                await audit(str(_principal_dict().get("sub") or "unknown"), "asset_governance_edit", asset_id,
                            request, (" ".join(f"{c['field']}={c.get('new')}" for c in out)
                                      + f" reason={str(body.get('reason') or '')[:200]}")[:1000])
            except Exception:
                pass  # the durable audit row is cc_asset_governance_events, written in the transaction
        return {"ok": True, "changes": out}

    @app.put("/api/admin/catalog/tool-bindings")
    async def admin_tool_binding(request: Request):
        """Capability governance G2: bind a duplicated tool / MCP server name (`kind`, `name`) to one registration
        (`asset_id`) with a required `reason`. Choosing one disables the others for that name, so it needs `manage`
        on the organization (write's target check), not only on one schema. Rust validates; audited first; the
        catalog version moves. 409 with Rust's reason when refused."""
        body, err = await _json_body(request)
        if err:
            return err
        out, err = await run_in_threadpool(
            write, lambda c, actor: store.bind_tool(c, body.get("kind"), body.get("name"), body.get("asset_id"),
                                                    body.get("reason"), actor), catalog.ORG_DEFAULT)
        if err:
            return err
        if audit is not None:
            try:
                await audit(str(_principal_dict().get("sub") or "unknown"), "tool_binding", out["binding_key"],
                            request, f"asset={out['asset_id']} previous={out['previous']} "
                                     f"reason={str(body.get('reason') or '')[:200]}"[:1000])
            except Exception:
                pass  # the durable audit row is cc_asset_governance_events, written in the transaction
        return {"ok": True, **out}

    @app.post("/api/admin/catalog/assets")
    async def admin_add_asset(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        ns = body.get("namespace_id")
        if not isinstance(ns, str) or not ns.startswith("ns_") or not NODE_ID.match(ns):
            return _bad(400, "invalid namespace_id")
        desc = body.get("description") or ""
        if not isinstance(desc, str):
            return _bad(400, "description must be text")
        withdrew: dict = {}
        out, err = await run_in_threadpool(write, lambda c, actor: store.add_asset(
            c, ns, body.get("kind"), body.get("name"), desc, actor), ns, withdrew)
        if err:
            return err
        return await answer(request, withdrew, "tool_register", out, f"namespace={ns} kind={body.get('kind')} "
                            f"name={body.get('name')}", {"ok": True, "id": out})

    @app.get("/api/admin/catalog/effective")
    def admin_effective(user: str = "", node: str = ""):
        if not NODE_ID.match(node or ""):
            return _bad(400, "invalid node")
        u = app.state.users.get_user(user) if user else None
        if u is None:
            return _bad(404, "no such user")

        def eff(conn, snap, _who):
            who = catalog.principal(u.username, u.role, store.grants_for(conn, u.username))
            return {"user": u.username, "role": u.role, "node_id": node, "effective": catalog.effective(snap, who, node),
                    "grants": store.grants_for(conn, u.username)}

        out, err = read(eff)
        return err or out

    # ── What my agents use (catalog re-plan, phase 1): the registry built from traffic, and an asset's effective policy ──

    @app.get("/api/catalog/registry")
    def catalog_registry(request: Request, kind: str = "", node: str = ""):
        """Rows, health strip and producer findings for "What my agents use". Rust (cc-catalog usage_registry) decides
        every status and count; this reads the facts. Registrations are the assets in the schemas Rust lets the caller
        read (the derived scope narrows them); traffic is shown to an organization-wide reader, to local mode, and to a
        caller at a department or organization view level (their run set), never to anyone else. `node` (an `org_`,
        `cat_` or `ns_` id from /api/catalog/levels) narrows it to the registrations under that node; below the
        organization, names seen in traffic that nobody registered are left out (`attributed_only: true`)."""
        from context_compiler import usage_registry as ur
        from context_compiler import view_level
        if kind and kind not in ur.KINDS:
            return _bad(400, "unknown kind")
        if node and not NODE_ID.match(node):
            return _bad(400, "invalid node")

        def build(conn, snap, who):
            import time as _time
            ns, scoped, err = _scope_namespaces(snap, who, node)
            if err is not None:
                return err
            org_wide = mode() == "local" or _decide(snap, who, catalog.ORG_DEFAULT, "read")
            level = view_level.current_set()
            traffic = bool(org_wide or level is not None)
            now = int(_time.time())
            out = ur.assess(ur.observed_facts(conn, now, level) if traffic else [],
                            ur.registered_facts(conn, ns, bool(org_wide) and not scoped), now, attributed_only=scoped)
            if kind:
                out["rows"] = [r for r in out["rows"] if r["kind"] == kind]
            can_register = next((n for n in (["ns_default"] + list(ns)) if n in ns and _decide(snap, who, n, "manage")), None)
            return {**out, "mode": mode(), "window_days": ur.WINDOW_DAYS, "filters": list(ur.FILTERS), "node": node or None,
                    "attributed_only": scoped,
                    "traffic": "shown" if traffic else "scoped_out", "register_namespace": can_register,
                    "cost_basis": "Tool cost is the share of the model turn that proposed each call; agent cost is the run's recorded cost."}

        out, err = read(build, request)
        if err is None and hasattr(out, "status_code"):
            return out
        return err or _ok(out)

    @app.get("/api/catalog/health")
    def catalog_health(request: Request, node: str = ""):
        """The Catalog health strip (Actions page, Browse "What my agents use"): owned, classified, under a policy, used in
        30 days, shadow tools. Rust (cc-catalog usage_registry `catalog_health`) decides every figure from the same rows as
        /api/catalog/registry, so each count equals its Browse filter. Same visibility rules as the registry route: traffic
        tiles are "not recorded" for a caller who may not see traffic. `node` narrows it to one node of the hierarchy
        (as for /api/catalog/registry); the shadow tile is then "not recorded", since an unregistered name belongs to no node."""
        from context_compiler import usage_registry as ur
        from context_compiler import view_level
        if node and not NODE_ID.match(node):
            return _bad(400, "invalid node")

        def build(conn, snap, who):
            import time as _time
            ns, scoped, err = _scope_namespaces(snap, who, node)
            if err is not None:
                return err
            org_wide = mode() == "local" or _decide(snap, who, catalog.ORG_DEFAULT, "read")
            level = view_level.current_set()
            traffic = bool(org_wide or level is not None)
            now = int(_time.time())
            return {**ur.catalog_health(ur.observed_facts(conn, now, level) if traffic else [],
                                        ur.registered_facts(conn, ns, bool(org_wide) and not scoped), now, traffic,
                                        attributed_only=scoped), "mode": mode(), "node": node or None, "attributed_only": scoped}

        out, err = read(build, request)
        if err is None and hasattr(out, "status_code"):
            return out
        return err or _ok(out)

    @app.get("/api/catalog/assets/{asset_id}/effective-policy")
    def catalog_asset_effective_policy(asset_id: str, request: Request):
        """The settings an asset has today, each with its value and who set it (read only). Visible iff the asset is
        (same rule as the asset page); anything else is the same 404."""
        if not store.ASSET_ID.match(asset_id):
            return _bad(400, "invalid asset id")
        from context_compiler import usage_registry as ur

        def one(conn, snap, who):
            asset = store.asset_get(conn, asset_id)
            if asset is None:
                return None
            ns = asset["namespace_id"]
            if ns not in {n["id"] for n in _tree(snap, who)}:
                return None
            if isinstance(who, _WorkspaceView) and catalog.core_supports_assets():
                a = who.asset_answer(asset_id, "read")
                if not a["allowed"]:
                    return None
                eff = a.get("effective")
            elif _decide(snap, who, ns, "read"):
                eff = _effective(snap, who, ns)
            else:
                return None
            access = None
            if isinstance(eff, dict) and eff.get("privilege"):
                src = eff.get("source")
                access = {"privilege": str(eff.get("privilege")), "source": None if src is None else str(src),
                          "capped": bool(eff.get("capped"))}
            return {"asset": {"id": asset["id"], "kind": asset["kind"], "name": asset["name"]},
                    **ur.effective_policy(ur.policy_facts(conn, asset_id, access))}

        out, err = read(one, request)
        if err:
            return err
        return _ok(out) if out is not None else _bad(404, "no such asset, or it is not visible to you")

    # ── The Context catalog page's own endpoints (level picker, roll-up, policy locks and exceptions, registry writes) ──
    from types import SimpleNamespace
    from context_compiler import catalog_view_api
    catalog_view_api.register(app, SimpleNamespace(read=read, write=write, record=record, answer=answer, mode=mode, cache=cache))
