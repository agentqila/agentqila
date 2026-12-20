"""Effective-access export and role-change history (access plan, phase E). Account console routes, org admins only
(permission `users`, scope class `account`), 404 outside shared mode:

- `GET /api/account/access-report?format=json|csv`: one row per person and node (org, department, workspace,
  namespace) the person has a role on: `{person, name, kind, status, node_kind, node_id, node_name, role, source,
  capped, last_sign_in, service_principals, workspace_tokens, device_logins, api_keys}`. Every role and source is Rust's
  (`access_view`, which loops the core's `effective_access` per person); this module flattens and writes. At most
  `ROW_LIMIT` rows (`truncated: true` when more exist; the CSV ends with a `# truncated` line). A CSV cell that starts
  with `=`, `+`, `-`, `@`, a tab or a carriage return is prefixed with `'` (spreadsheet formula injection).
- `GET /api/account/access-history?principal=&node=&since=&limit=`: role and access changes from the audit log, newest
  first: `{rows: [{id, when, actor, action, stage, subject, node, before, after, detail}], truncated}`. `stage` is
  `requested` for a row written before the change (strict audit) and `done` for one written after. `detail` keeps only
  fields on a safe list; an instance setting's value, a password or any secret is never in a row.

Rows are read, never written (the export itself leaves one audit row, `access_report_export`)."""
from __future__ import annotations

import csv
import io
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import access_view, catalog
from context_compiler.catalog_api import _bad, _principal_dict

logger = logging.getLogger("context_compiler.access_report")

ROW_LIMIT = 20000
#: people read for the report or a review snapshot; more answers `too_many_people`
MAX_PEOPLE = 5000
HISTORY_DEFAULT, HISTORY_MAX, HISTORY_SCAN = 100, 500, 5000
ID_SEG = re.compile(r"^[A-Za-z0-9_.@:-]{1,255}$")
CSV_COLUMNS = ("person", "name", "kind", "status", "node_kind", "node_id", "node_name", "role", "source", "capped",
               "last_sign_in", "service_principals", "workspace_tokens", "device_logins", "api_keys")
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

#: audit actions that record an access change; `done` ones are written after the change took effect
REQUESTED = ("custom_role_change", "role_assignment_change", "ws_ownership_transfer", "workspace_delete",
             "user_password_reset", "instance_setting_change", "access_review_create", "access_review_decide",
             "access_review_close", "access_review_apply")
DONE = ("user_create", "user_update", "user_delete", "ws_member_set", "ws_member_remove", "ws_ownership_transferred",
        "workspace_deleted", "custom_role_changed", "role_assignment_changed", "delegation_grant", "delegation_revoke",
        "group_mapping_set", "group_mapping_delete", "role_mapping_set", "role_mapping_delete")
HISTORY_ACTIONS = REQUESTED + DONE
#: the only audit detail fields a history row shows
SAFE_FIELDS = {"principal", "role", "ws_role", "active", "to", "demote", "workspace", "scope", "actor_role", "name", "op",
               "node", "level", "actions", "group", "before", "after", "old", "new", "from", "review", "scope_kind"}

ROUTES = (("GET", "/api/account/access-report"), ("GET", "/api/account/access-history"))


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else None


def _signin(v: Any) -> Optional[str]:
    """An account's `last_login` (epoch seconds or an ISO string) as ISO, or None."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return datetime.fromtimestamp(float(v), tz=timezone.utc).isoformat()
    if isinstance(v, str) and v:
        return v
    return _iso(v)


def csv_cell(v: Any) -> str:
    """One CSV cell as text: a string that a spreadsheet would read as a formula gets a leading `'`."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    s = str(v)
    return "'" + s if s.startswith(FORMULA_START) else s


def csv_line(values: Any) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerow([csv_cell(v) for v in values])
    return buf.getvalue()


# --- people and their node rows ---------------------------------------------------------------------------------------

def people(conn: Any) -> list:
    """`[(principal_id, display_name, status)]` of the person principals, active first; MAX_PEOPLE + 1 at most."""
    return [(r[0], r[1] or r[0], r[2]) for r in conn.execute(
        """SELECT principal_id, display_name, status FROM cc_principals WHERE kind = 'user'
           ORDER BY (status = 'active') DESC, principal_id LIMIT %s""", (MAX_PEOPLE + 1,)).fetchall()]


def accounts_of(app: Any, conn: Any) -> dict:
    """`{username: {role, sso, last_login}}` of the dashboard accounts."""
    store = getattr(app.state, "users", None)
    out: dict = {}
    if store is None:
        return out
    sso = {r[0] for r in conn.execute("SELECT username FROM cc_sso_accounts WHERE principal_id = username").fetchall()}
    for u in store.list_users():
        out[u["username"]] = {"role": str(u.get("role") or ""), "sso": u["username"] in sso,
                              "last_login": u.get("last_login")}
    return out


def node_rows(conn: Any, user: str, org: str, account: Optional[dict], mode: str = "shared") -> Optional[list]:
    """The person's effective-access nodes flattened to `[{principal, node_kind, node_id, node_name, parent, role,
    source, capped, granted_on}]`; None when the principal is unknown. Raises RuntimeError when the core cannot answer
    (the caller says so: no empty grant)."""
    facts = access_view._facts(conn, user, org, {"role": account["role"], "sso": account["sso"]} if account else None, mode)
    if facts is None:
        return None
    facts.pop("_principal", None)
    facts.pop("_groups", None)
    out = access_view._call(facts)
    if out is None:
        raise RuntimeError("the access core could not answer")
    return [{"principal": user, "node_kind": n["kind"], "node_id": n["id"], "node_name": n.get("name", ""),
             "parent": n.get("parent", ""), "role": n["role"], "source": n["source"], "capped": bool(n.get("capped")),
             "granted_on": n.get("granted_on")} for n in out["nodes"]]


def credential_counts(conn: Any, user: str) -> dict:
    c = {"service_principal": 0, "workspace_token": 0, "device_login": 0, "api_key": 0}
    for row in access_view.credentials(conn, user):
        if row["kind"] in c:
            c[row["kind"]] += 1
    return c


class ReportState:
    """Whether the rows were cut at the limit (set while the generator runs)."""
    truncated = False


def report_rows(conn: Any, app: Any, org: str, state: ReportState) -> Iterator[dict]:
    """The export rows, at most ROW_LIMIT; `state.truncated` is true afterwards when more exist."""
    accs = accounts_of(app, conn)
    n = 0
    for pid, name, status in people(conn):
        acc = accs.get(pid)
        rows = node_rows(conn, pid, org, acc)
        if not rows:
            continue
        creds = credential_counts(conn, pid)
        signin = _signin((acc or {}).get("last_login"))
        for r in rows:
            if n >= ROW_LIMIT:
                state.truncated = True
                return
            n += 1
            yield {"person": pid, "name": name, "kind": "user", "status": status, "node_kind": r["node_kind"],
                   "node_id": r["node_id"], "node_name": r["node_name"], "role": r["role"], "source": r["source"],
                   "capped": r["capped"], "last_sign_in": signin, "service_principals": creds["service_principal"],
                   "workspace_tokens": creds["workspace_token"], "device_logins": creds["device_login"],
                   "api_keys": creds["api_key"]}


# --- history ----------------------------------------------------------------------------------------------------------

def parse_detail(detail: str) -> dict:
    """The safe fields of an audit detail (JSON object or `k=v k=v` text); anything else is dropped."""
    out: dict = {}
    d = (detail or "").strip()
    if d.startswith("{"):
        try:
            obj = json.loads(d)
        except ValueError:
            obj = {}
        if isinstance(obj, dict):
            out = {str(k): v for k, v in obj.items()}
    else:
        for tok in d.split():
            if "=" in tok:
                k, _, v = tok.partition("=")
                out[k] = v
    return {k: (v if isinstance(v, (str, int, float, bool)) or v is None else json.dumps(v)[:200])
            for k, v in out.items() if k in SAFE_FIELDS}


def subject_and_node(action: str, resource: str, d: dict) -> tuple:
    if action.startswith("user_"):
        return resource, "org"
    if action in ("ws_member_set", "ws_member_remove"):
        return str(d.get("principal") or ""), resource
    if action.startswith("ws_ownership_transfer"):
        return str(d.get("to") or ""), resource
    if action.startswith("workspace_delete"):
        return "", resource
    if action in ("role_assignment_change", "role_assignment_changed"):
        return str(d.get("principal") or ""), str(d.get("node") or "")
    if action in ("delegation_grant", "delegation_revoke"):
        return str(d.get("principal") or ""), str(d.get("scope") or "")
    if action == "instance_setting_change":
        return resource, "instance"
    if action.startswith("custom_role_change"):
        return resource, "org"
    return resource, ""


def history_row(r: tuple) -> dict:
    rid, ts, action, resource, actor, detail = r
    action = action or ""
    fields = parse_detail(detail or "")
    if action == "instance_setting_change":
        fields = {"name": str(resource or "")}  # the value is withheld: a setting can hold a secret
    subject, node = subject_and_node(action, resource or "", fields)
    before = fields.get("before", fields.get("old"))
    after = fields.get("after", fields.get("new"))
    return {"id": rid, "when": _iso(ts), "actor": actor or "unknown", "action": action,
            "stage": "requested" if action in REQUESTED else "done", "subject": subject, "node": node,
            "before": before, "after": after, "detail": fields}


def history(conn: Any, *, orgs: Optional[list], principal: str = "", node: str = "", since: Optional[datetime] = None,
            limit: int = HISTORY_DEFAULT) -> dict:
    where, params = ["action = ANY(%s)"], [list(HISTORY_ACTIONS)]
    if orgs is not None:
        where.append("org_id = ANY(%s)")
        params.append(list(orgs))
    if since is not None:
        where.append("timestamp >= %s")
        params.append(since)
    rows = conn.execute(
        f"SELECT id, timestamp, action, resource_id, actor, detail FROM cc_audit_log WHERE {' AND '.join(where)} "
        "ORDER BY timestamp DESC, id DESC LIMIT %s", (*params, HISTORY_SCAN + 1)).fetchall()
    scan_cut = len(rows) > HISTORY_SCAN
    out = []
    for r in rows[:HISTORY_SCAN]:
        row = history_row(r)
        if principal and principal not in (row["subject"], row["actor"]):
            continue
        if node and node != row["node"] and not row["node"].endswith(":" + node):
            continue
        out.append(row)
        if len(out) > limit:
            break
    truncated = len(out) > limit or (scan_cut and len(out) <= limit)
    return {"rows": out[:limit], "limit": limit, "truncated": truncated}


def parse_since(v: Optional[str]) -> Optional[datetime]:
    """An ISO date or datetime (UTC when it has no zone); raises ValueError when it is neither."""
    if not v:
        return None
    t = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# --- routes -----------------------------------------------------------------------------------------------------------

from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    from fastapi.responses import StreamingResponse

    def shared() -> bool:
        """Whether the workspace hierarchy is on: a shared install, or a local one with CC_LOCAL_WORKSPACES not off."""
        return workspace_mode.workspace_features(app)

    org = catalog.ORG_DEFAULT

    def collect() -> tuple:
        """(rows, truncated) for the JSON answer, or (None, error response)."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        try:
            with db._pool.connection() as conn:
                try:
                    st = ReportState()
                    rows = list(report_rows(conn, app, org, st))
                    return (rows, st.truncated), None
                finally:
                    conn.rollback()
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("access report failed: %s", type(e).__name__)
            return None, _bad(503, "access report failed")

    def csv_stream(db: Any) -> Iterator[str]:
        yield csv_line(CSV_COLUMNS)
        st = ReportState()
        with db._pool.connection() as conn:
            try:
                for r in report_rows(conn, app, org, st):
                    yield csv_line([r[c] for c in CSV_COLUMNS])
                if st.truncated:
                    yield csv_line([f"# truncated: at most {ROW_LIMIT} rows"])
            finally:
                conn.rollback()

    async def note(request: Request, fmt: str) -> None:
        if audit is not None:
            await audit(str(_principal_dict().get("sub") or "unknown"), "access_report_export", "org", request, f"format={fmt}")

    @app.get("/api/account/access-report")
    async def access_report(request: Request, format: str = "json"):  # noqa: A002 - the query parameter's name
        if not shared():
            return _bad(404, "not found")
        if format not in ("json", "csv"):
            return _bad(400, "format must be json or csv")
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        await note(request, format)
        if format == "csv":
            return StreamingResponse(csv_stream(db), media_type="text/csv; charset=utf-8",
                                     headers={"Content-Disposition": 'attachment; filename="effective-access.csv"',
                                              "Cache-Control": "no-store"})
        got, err = await run_in_threadpool(collect)
        if err is not None:
            return err
        rows, truncated = got
        return {"rows": rows, "count": len(rows), "limit": ROW_LIMIT, "truncated": truncated}

    @app.get("/api/account/access-history")
    async def access_history(principal: str = "", node: str = "", since: str = "", limit: int = HISTORY_DEFAULT):
        if not shared():
            return _bad(404, "not found")
        for v in (principal, node):
            if v and not ID_SEG.match(v):
                return _bad(400, "invalid filter")
        try:
            t = parse_since(since)
        except ValueError:
            return _bad(400, "since must be an ISO date or time")
        limit = max(1, min(int(limit), HISTORY_MAX))
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        from context_compiler import rls
        from context_compiler.dashboard.scope import current_scope
        orgs = rls.audit_org_filter(current_scope())

        def read():
            with db._pool.connection() as conn:
                try:
                    return history(conn, orgs=orgs, principal=principal, node=node, since=t, limit=limit)
                finally:
                    conn.rollback()
        try:
            return await run_in_threadpool(read)
        except Exception as e:  # noqa: BLE001
            logger.warning("access history failed: %s", type(e).__name__)
            return _bad(503, "access history failed")
