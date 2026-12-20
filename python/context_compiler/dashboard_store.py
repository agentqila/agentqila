"""Workspace dashboards: versioned widget specs stored per workspace, next to the curated ones that live in Rust.

What a spec may contain is decided by Rust (`cc_observe::widgets`, through `widget_spec`); this module stores and
versions it. Curated dashboards are never rows: `curated:<page>` ids answer from the Rust constants, they cannot be
updated or deleted, and editing one means duplicating it (the copy remembers the curated key and version, so "the
original changed" can be told; it is never updated behind the owner's back).

Dashboards belong to a workspace (`workspace_id` is never NULL; local mode uses the one workspace). A save carries
`expected_version`; a second save of the same version is refused (`dashboard_version_conflict`), the UI offers a reload."""
from __future__ import annotations

import json
import secrets
from typing import Any, Optional

from context_compiler import widget_spec

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_dashboards (
 dashboard_id VARCHAR(48) PRIMARY KEY,
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 page VARCHAR(24) NOT NULL CHECK(page IN ('overview','control_tower','cost')),
 name VARCHAR(128) NOT NULL,
 version BIGINT NOT NULL DEFAULT 1,
 spec JSONB NOT NULL,
 curated_key VARCHAR(48),
 curated_version BIGINT,
 is_default BOOLEAN NOT NULL DEFAULT FALSE,
 created_by VARCHAR(255) NOT NULL,
 updated_by VARCHAR(255) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE(workspace_id, page, name)
);
CREATE UNIQUE INDEX IF NOT EXISTS cc_dashboards_one_default ON cc_dashboards(workspace_id, page) WHERE is_default;
"""

CURATED_PREFIX = "curated:"
#: The export envelope: `format` and `format_version` are checked, nothing else is trusted.
EXPORT_FORMAT = "cc-dashboard"
EXPORT_VERSION = 1
MAX_PER_PAGE = 50
_FIELDS = ("dashboard_id, workspace_id, page, name, version, spec, curated_key, curated_version, is_default, "
           "created_by, updated_by, created_at, updated_at")


class DashboardError(Exception):
    """A refusal; `code` is a stable word, `message` safe to show, `errors` the Rust validation errors if any."""

    def __init__(self, code: str, message: str = "", errors: Optional[list] = None, status: int = 422):
        super().__init__(code)
        self.code, self.message, self.errors, self.status = code, message or code.replace("_", " "), errors or [], status

    def payload(self) -> dict:
        return {"error": self.code, "message": self.message, **({"errors": self.errors} if self.errors else {})}


class Conflict(DashboardError):
    """A save against a version that moved, or a name already taken."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(code, message, status=409)


class NotFound(DashboardError):
    def __init__(self, code: str = "dashboard_not_found"):
        super().__init__(code, "dashboard not found", status=404)


def ensure_schema(conn: Any) -> None:
    """Create cc_dashboards (idempotent). The caller commits."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)


def is_curated(dashboard_id: str) -> bool:
    return isinstance(dashboard_id, str) and dashboard_id.startswith(CURATED_PREFIX)


def curated_id(key: str) -> str:
    return CURATED_PREFIX + key


def _body(spec: dict) -> dict:
    """The part of a dashboard that is stored: widgets, regions, filter bar, footer, window, guide."""
    return {k: v for k, v in spec.items() if k in ("widgets", "regions", "filter_bar", "footer", "default_window", "guide")}


def validated(spec: Any, page: str) -> dict:
    """The normalised stored body of `spec` for `page`, or DashboardError(invalid_dashboard) with Rust's messages."""
    r = widget_spec.validate_dashboard(spec, page)
    if not r["ok"]:
        raise DashboardError("invalid_dashboard", "; ".join(e["message"] for e in r["errors"][:5]), r["errors"])
    return _body(r["spec"])


def _row(row: tuple) -> dict:
    (did, ws, page, name, version, spec, ckey, cver, default, created_by, updated_by, created, updated) = row
    cur = widget_spec.curated_by_key(ckey) if ckey else None
    return {"id": did, "workspace_id": ws, "page": page, "name": name, "version": int(version), "read_only": False,
            "spec": spec if isinstance(spec, dict) else json.loads(spec), "curated_key": ckey,
            "curated_version": cver, "curated_changed": bool(cur and cver is not None and int(cver) != int(cur["version"])),
            "is_default": bool(default), "created_by": created_by, "updated_by": updated_by,
            "created_at": created.isoformat() if created else None, "updated_at": updated.isoformat() if updated else None}


def _curated_view(d: dict) -> dict:
    return {"id": curated_id(d["key"]), "workspace_id": None, "page": d["page"], "name": d["name"],
            "version": int(d["version"]), "read_only": True, "curated_key": d["key"], "curated_version": int(d["version"]),
            "curated_changed": False, "is_default": False, "created_by": None, "updated_by": None,
            "created_at": None, "updated_at": None,
            "spec": {k: v for k, v in d.items() if k not in ("key", "page", "name", "version", "read_only")}}


def _summary(d: dict) -> dict:
    return {k: v for k, v in d.items() if k != "spec"}


def get(conn: Any, workspace: str, dashboard_id: str) -> dict:
    """One dashboard with its spec (curated ids answer from Rust). NotFound for another workspace's id."""
    if is_curated(dashboard_id):
        d = widget_spec.curated_by_key(dashboard_id[len(CURATED_PREFIX):])
        if d is None:
            raise NotFound()
        return _curated_view(d)
    row = conn.execute(f"SELECT {_FIELDS} FROM cc_dashboards WHERE workspace_id=%s AND dashboard_id=%s",
                       (workspace, dashboard_id)).fetchone()
    if row is None:
        raise NotFound()
    return _row(row)


def list_for_page(conn: Any, workspace: str, page: str) -> dict:
    """{page, dashboards: [summary...], default: id}: the curated dashboard of the page first, then the workspace's
    own; `default` is the workspace's default row, else the curated one."""
    if page not in ("overview", "control_tower", "cost"):
        raise DashboardError("invalid_page", "page must be overview, control_tower or cost")
    curated = [_summary(_curated_view(d)) for d in widget_spec.curated(page)]
    rows = conn.execute(f"SELECT {_FIELDS} FROM cc_dashboards WHERE workspace_id=%s AND page=%s ORDER BY name LIMIT %s",
                        (workspace, page, MAX_PER_PAGE)).fetchall()
    saved = [_summary(_row(r)) for r in rows]
    default = next((d["id"] for d in saved if d["is_default"]), curated[0]["id"] if curated else None)
    return {"page": page, "dashboards": curated + saved, "default": default}


def _audit(conn: Any, actor: str, action: str, resource: str, old: Any, new: Any) -> None:
    from context_compiler import cost_store
    try:
        cost_store._audit(conn, actor, action, resource, old, new)
    except Exception as e:  # an unwritable audit trail refuses the write
        raise DashboardError("audit_unavailable", "the change could not be recorded", status=503) from e


def _name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 128:
        raise DashboardError("invalid_dashboard_name", "a dashboard name is 1-128 characters")
    return name.strip()


def _free_copy_name(conn: Any, workspace: str, page: str, source_name: str) -> str:
    """`<source>, my copy`, or the first `<source>, my copy N` (N from 2) no dashboard of the page has; always <= 128."""
    taken = {r[0] for r in conn.execute("SELECT name FROM cc_dashboards WHERE workspace_id=%s AND page=%s",
                                        (workspace, page)).fetchall()}
    for n in range(1, MAX_PER_PAGE + 2):
        tail = ", my copy" if n == 1 else f", my copy {n}"
        cand = source_name[:128 - len(tail)].rstrip() + tail
        if cand not in taken:
            return cand
    return source_name[:100] + ", my copy " + secrets.token_hex(3)  # unreachable below the per-page cap


def create(conn: Any, workspace: str, page: str, name: Any, spec: Any = None, from_id: Optional[str] = None,
           actor: str = "") -> dict:
    """A new workspace dashboard: blank (no widgets), from a `spec`, or a duplicate of `from_id` (curated or one of
    this workspace's). A duplicate of a curated dashboard remembers its key and version. Name taken: Conflict."""
    ckey, cver = None, None
    if from_id is not None:
        src = get(conn, workspace, from_id)
        if src["page"] != page:
            raise DashboardError("page_mismatch", "a dashboard can only be copied within its page")
        spec = src["spec"]
        ckey, cver = src["curated_key"], src["curated_version"]
        if name is None:  # no name asked for: "X, my copy", then "X, my copy 2", ... (an explicit name that is taken is refused)
            name = _free_copy_name(conn, workspace, page, src["name"])
    name = _name(name)
    if from_id is None and spec is None:
        spec = {"widgets": []}
    body = validated(spec, page)
    if conn.execute("SELECT 1 FROM cc_dashboards WHERE workspace_id=%s AND page=%s AND name=%s",
                    (workspace, page, name)).fetchone():
        raise Conflict("dashboard_exists", "a dashboard with this name already exists")
    count = conn.execute("SELECT COUNT(*) FROM cc_dashboards WHERE workspace_id=%s AND page=%s", (workspace, page)).fetchone()[0]
    if count >= MAX_PER_PAGE:
        raise DashboardError("too_many_dashboards", f"at most {MAX_PER_PAGE} dashboards per page")
    did = "dash_" + secrets.token_hex(8)
    conn.execute("INSERT INTO cc_dashboards(dashboard_id,workspace_id,page,name,spec,curated_key,curated_version,created_by,updated_by)"
                 " VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)",
                 (did, workspace, page, name, json.dumps(body), ckey, cver, actor or "unknown", actor or "unknown"))
    _audit(conn, actor, "dashboard_create", did, None, {"page": page, "name": name, "from": from_id})
    return get(conn, workspace, did)


def my_copy(conn: Any, workspace: str, curated_dashboard_id: str, actor: str = "") -> dict:
    """The workspace's own copy of a curated dashboard, for the edit flow: an existing copy of that curated key on that
    page is reused (the oldest), otherwise one is created named `<Title>: my copy` (`: my copy 2`... when taken).
    Answers the dashboard plus `created` (False when reused). Idempotent, also under concurrent calls (advisory lock)."""
    if not is_curated(curated_dashboard_id):
        raise DashboardError("not_curated", "only a curated dashboard has a copy to make", status=422)
    src = get(conn, workspace, curated_dashboard_id)
    page, key = src["page"], src["curated_key"]
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"cc_dash_copy|{workspace}|{page}|{key}",))
    row = conn.execute(f"SELECT {_FIELDS} FROM cc_dashboards WHERE workspace_id=%s AND page=%s AND curated_key=%s "
                       "ORDER BY created_at, dashboard_id LIMIT 1", (workspace, page, key)).fetchone()
    if row is not None:
        return {**_row(row), "created": False}
    taken = {r[0] for r in conn.execute("SELECT name FROM cc_dashboards WHERE workspace_id=%s AND page=%s",
                                        (workspace, page)).fetchall()}
    name = None
    for n in range(1, MAX_PER_PAGE + 2):
        tail = ": my copy" if n == 1 else f": my copy {n}"
        cand = src["name"][:128 - len(tail)].rstrip() + tail
        if cand not in taken:
            name = cand
            break
    made = create(conn, workspace, page, name or (src["name"][:100] + ": my copy " + secrets.token_hex(3)),
                  from_id=curated_dashboard_id, actor=actor)
    return {**made, "created": True}


def save(conn: Any, workspace: str, dashboard_id: str, spec: Any, expected_version: Any, actor: str,
         name: Any = None, acknowledge_original: bool = False) -> dict:
    """Replace a workspace dashboard's spec (and optionally its name). `expected_version` must be the stored version;
    otherwise Conflict(dashboard_version_conflict). A curated id is refused (read_only): duplicate it first.
    A save keeps `curated_version`; `acknowledge_original` moves it to the original's current version without touching
    the spec ("keep my version": `curated_changed` clears). It needs a duplicate whose original still exists."""
    if is_curated(dashboard_id):
        raise DashboardError("curated_read_only", "a curated dashboard cannot be changed: duplicate it first", status=403)
    if type(expected_version) is not int:
        raise DashboardError("expected_version_required", "expected_version must be a whole number")
    row = conn.execute(f"SELECT {_FIELDS} FROM cc_dashboards WHERE workspace_id=%s AND dashboard_id=%s FOR UPDATE",
                       (workspace, dashboard_id)).fetchone()
    if row is None:
        raise NotFound()
    old = _row(row)
    if old["version"] != expected_version:
        raise Conflict("dashboard_version_conflict", "someone else saved this dashboard: reload to see their version")
    body = validated(spec, old["page"])
    new_name = old["name"] if name is None else _name(name)
    if new_name != old["name"] and conn.execute(
            "SELECT 1 FROM cc_dashboards WHERE workspace_id=%s AND page=%s AND name=%s",
            (workspace, old["page"], new_name)).fetchone():
        raise Conflict("dashboard_exists", "a dashboard with this name already exists")
    if acknowledge_original is not True and acknowledge_original is not False:
        raise DashboardError("invalid_dashboard", "acknowledge_original must be true or false")
    cver = old["curated_version"]
    if acknowledge_original:
        cver = int(_original(old)["version"])
    conn.execute("UPDATE cc_dashboards SET spec=%s::jsonb, name=%s, curated_version=%s, version=version+1, updated_by=%s, "
                 "updated_at=NOW() WHERE dashboard_id=%s", (json.dumps(body), new_name, cver, actor or "unknown", dashboard_id))
    _audit(conn, actor, "dashboard_save", dashboard_id, {"version": old["version"]},
           {"version": old["version"] + 1, **({"acknowledged_original": cver} if acknowledge_original else {})})
    return get(conn, workspace, dashboard_id)


def _original(d: dict) -> dict:
    """The curated dashboard a duplicate came from, or DashboardError (not a duplicate / the original is gone)."""
    if not d["curated_key"]:
        raise DashboardError("no_original", "this dashboard is not a copy of a curated one")
    cur = widget_spec.curated_by_key(d["curated_key"])
    if cur is None:
        raise DashboardError("original_not_found", "the original dashboard no longer exists", status=404)
    return cur


def adopt_original(conn: Any, workspace: str, dashboard_id: str, expected_version: Any, actor: str) -> dict:
    """Replace a duplicate's spec with its original's current curated spec ("use the new original"): a new version,
    `curated_version` moves to the original's, `curated_changed` clears. The new spec is validated by Rust like any save.
    Same `expected_version` rule as `save`. A curated id or a dashboard that is not a copy of one is refused."""
    if is_curated(dashboard_id):
        raise DashboardError("curated_read_only", "a curated dashboard cannot be changed: duplicate it first", status=403)
    if type(expected_version) is not int:
        raise DashboardError("expected_version_required", "expected_version must be a whole number")
    row = conn.execute(f"SELECT {_FIELDS} FROM cc_dashboards WHERE workspace_id=%s AND dashboard_id=%s FOR UPDATE",
                       (workspace, dashboard_id)).fetchone()
    if row is None:
        raise NotFound()
    old = _row(row)
    if old["version"] != expected_version:
        raise Conflict("dashboard_version_conflict", "someone else saved this dashboard: reload to see their version")
    cur = _original(old)
    body = validated(_curated_view(cur)["spec"], old["page"])
    conn.execute("UPDATE cc_dashboards SET spec=%s::jsonb, curated_version=%s, version=version+1, updated_by=%s, "
                 "updated_at=NOW() WHERE dashboard_id=%s", (json.dumps(body), int(cur["version"]), actor or "unknown", dashboard_id))
    _audit(conn, actor, "dashboard_adopt_original", dashboard_id, {"version": old["version"], "curated_version": old["curated_version"]},
           {"version": old["version"] + 1, "curated_version": int(cur["version"])})
    return get(conn, workspace, dashboard_id)


def delete(conn: Any, workspace: str, dashboard_id: str, actor: str) -> None:
    if is_curated(dashboard_id):
        raise DashboardError("curated_read_only", "a curated dashboard cannot be deleted", status=403)
    row = conn.execute("DELETE FROM cc_dashboards WHERE workspace_id=%s AND dashboard_id=%s RETURNING page, name",
                       (workspace, dashboard_id)).fetchone()
    if row is None:
        raise NotFound()
    _audit(conn, actor, "dashboard_delete", dashboard_id, {"page": row[0], "name": row[1]}, None)


def set_default(conn: Any, workspace: str, dashboard_id: str, actor: str) -> dict:
    """Make a workspace dashboard the page's default. A curated id clears the page's default (back to curated)."""
    if is_curated(dashboard_id):
        d = widget_spec.curated_by_key(dashboard_id[len(CURATED_PREFIX):])
        if d is None:
            raise NotFound()
        conn.execute("UPDATE cc_dashboards SET is_default=FALSE WHERE workspace_id=%s AND page=%s AND is_default",
                     (workspace, d["page"]))
        _audit(conn, actor, "dashboard_default", dashboard_id, None, {"default": dashboard_id})
        return list_for_page(conn, workspace, d["page"])
    cur = get(conn, workspace, dashboard_id)
    conn.execute("UPDATE cc_dashboards SET is_default=FALSE WHERE workspace_id=%s AND page=%s AND is_default",
                 (workspace, cur["page"]))
    conn.execute("UPDATE cc_dashboards SET is_default=TRUE WHERE dashboard_id=%s", (dashboard_id,))
    _audit(conn, actor, "dashboard_default", dashboard_id, None, {"default": dashboard_id})
    return list_for_page(conn, workspace, cur["page"])


def export(conn: Any, workspace: str, dashboard_id: str) -> dict:
    """The dashboard as a JSON document another workspace can import."""
    d = get(conn, workspace, dashboard_id)
    return {"format": EXPORT_FORMAT, "format_version": EXPORT_VERSION, "page": d["page"], "name": d["name"],
            "curated_key": d["curated_key"], "spec": _body(d["spec"])}


def import_dashboard(conn: Any, workspace: str, payload: Any, actor: str, name: Any = None) -> dict:
    """Create a dashboard from an export. Anything else than the envelope (an unknown key, a wrong format, a metric
    or dimension the catalogue does not have) is refused with a readable message and nothing is stored."""
    if not isinstance(payload, dict):
        raise DashboardError("invalid_import", "the file is not a dashboard export")
    extra = sorted(set(payload) - {"format", "format_version", "page", "name", "curated_key", "spec"})
    if extra:
        raise DashboardError("invalid_import", f"unknown key `{extra[0]}` in the dashboard file")
    if payload.get("format") != EXPORT_FORMAT or payload.get("format_version") != EXPORT_VERSION:
        raise DashboardError("invalid_import", "this is not a version 1 AgentQila dashboard file")
    if not isinstance(payload.get("spec"), dict):
        raise DashboardError("invalid_import", "the file holds no dashboard spec")
    page = payload.get("page")
    if page not in ("overview", "control_tower", "cost"):
        raise DashboardError("invalid_import", "the file names no valid page")
    return create(conn, workspace, page, name if name is not None else payload.get("name"), spec=payload.get("spec"),
                  actor=actor)
