"""Access review campaigns (access plan, phase E). Shared mode only (404 otherwise). Permission `read`, scope class
`global`: the handler's Rust decision (`cc_catalog::access_reviews`, through `access_review_store`) is the gate, like the
delegation routes, because a department or workspace admin reaches them too.

- `POST /api/account/access-reviews` `{name, scope_kind, scope_id, due_at?}` -> 201 `{review}`: snapshots who holds
  which role on the scope's nodes (the rows of `effective_access`, see `access_report.node_rows`).
- `GET /api/account/access-reviews` -> `{reviews}` (the ones whose owner scope the caller administers).
- `GET /api/account/access-reviews/{id}` -> `{review, items, actor_can_decide}`.
- `PUT /api/account/access-reviews/{id}/items/{item_id}` `{decision: keep|remove, note?}`.
- `POST /api/account/access-reviews/{id}/close` -> `{review, counts, pending}` (pending items stay pending).
- `POST /api/account/access-reviews/{id}/apply` `{dry_run?}`: for a closed review, performs the revocations of
  HAND-MADE assignments only (a workspace membership through the member-removal rules incl. last-admin protection, a
  custom-role assignment, a delegation); an assignment a group or the identity provider gives is reported as
  `needs_idp_change` with the group named and never removed here. `dry_run` answers the plan and changes nothing.

Every write writes its strict audit row first (`access_review_create`, `_decide`, `_close`, `_apply`) and changes
nothing when that row cannot be written. Errors are fixed messages."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import access_report, access_review_store as store, catalog, custom_role_access, delegation
from context_compiler import delegation_store, workspace_api
from context_compiler import custom_role_store
from context_compiler import workspace_store as ws_store
from context_compiler import ws_roles as wsr
from context_compiler.catalog_api import _bad, _json_body, _principal_dict
from context_compiler.dashboard import permissions
from context_compiler.delegation_api import facts_of_actor

logger = logging.getLogger("context_compiler.access_reviews_api")

REVIEW_ID = re.compile(r"^rev_[0-9a-f]{24}$")
ITEM_ID = re.compile(r"^ari_[0-9a-f]{24}$")
SCOPE_ID = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
CREATE_BODY = {"name", "scope_kind", "scope_id", "due_at"}
DECIDE_BODY = {"decision", "note"}
CHUNK_PEOPLE = 150
#: the row fields the core takes (it refuses unknown ones)
ROW_KEYS = ("principal", "node_kind", "node_id", "parent", "role", "source", "granted_on")
#: Rust's refusals and the status each answers with
STATUS = {"not_scope_admin": 403, "own_access": 403, "review_closed": 409, "review_open": 409, "invalid_decision": 422,
          "invalid_name": 422, "invalid_scope": 422}

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]

ROUTES = (("GET", "/api/account/access-reviews"), ("POST", "/api/account/access-reviews"),
          ("GET", "/api/account/access-reviews/{review_id}"),
          ("PUT", "/api/account/access-reviews/{review_id}/items/{item_id}"),
          ("POST", "/api/account/access-reviews/{review_id}/close"),
          ("POST", "/api/account/access-reviews/{review_id}/apply"))


def parse_due(v: Any) -> Optional[str]:
    """None for no due date, the ISO text of a valid date or time; raises ValueError otherwise."""
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise ValueError("due_at")
    t = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).isoformat()


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None, *,
                    strict_audit: Optional[Audit] = None) -> None:
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)
    org = catalog.ORG_DEFAULT

    def unavailable():
        return None if h.features() else _bad(404, "access_reviews_shared_mode_required")

    def refusal(answer: dict):
        from fastapi.responses import JSONResponse
        reason = str(answer.get("reason") or "refused")
        return JSONResponse(status_code=STATUS.get(reason, 422), content={"error": reason, "reason": reason})

    def actor_of(conn: Any) -> dict:
        f = facts_of_actor(conn, h)
        sc = f["scopes"]
        return {"sub": f["sub"], "org_admin": permissions.org_admin(f["role"]), "department_admin": sorted(sc["department_admin"]),
                "workspace_admin": sorted(sc["workspace_admin"])}

    def core_failed(e: Exception):
        logger.warning("access review core failed: %s", type(e).__name__)
        return _bad(503, "access review unavailable")

    async def strict(request: Request, action: str, resource: str, detail: str):
        if strict_audit is None:
            return None
        try:
            await strict_audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001
            return _bad(503, "audit_unavailable")
        return None

    def load(conn: Any, review_id: str):
        """(review, None) or (None, error response) for a review the caller administers (a stranger's is not found)."""
        rev = store.get_review(conn, org, review_id)
        if rev is None:
            return None, _bad(404, "review_not_found")
        if review_id not in store.visible(actor_of(conn), [store.with_lineage(conn, rev)]):
            return None, _bad(404, "review_not_found")
        return rev, None

    # ── create ──

    def snapshot_rows(conn: Any):
        """Per-person node rows of everyone, as `[[rows of one person]]` chunks of CHUNK_PEOPLE people."""
        ppl = access_report.people(conn)
        if len(ppl) > access_report.MAX_PEOPLE:
            raise _Refuse(422, "too_many_people")
        accs = access_report.accounts_of(app, conn)
        chunk: list = []
        for n, (pid, _name, status) in enumerate(ppl, 1):
            if status != "active":
                continue
            rows = access_report.node_rows(conn, pid, org, accs.get(pid))
            chunk.extend({k: r[k] for k in ROW_KEYS} for r in rows or [])
            if n % CHUNK_PEOPLE == 0:
                yield chunk
                chunk = []
        if chunk:
            yield chunk

    class _Refuse(Exception):
        def __init__(self, status: int, reason: str) -> None:
            super().__init__(reason)
            self.status, self.reason = status, reason

        def response(self):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=self.status, content={"error": self.reason, "reason": self.reason})

    def guarded(fn):
        """fn(conn) with the core's failures and our refusals turned into responses; (result, None) or (None, error)."""
        def run(conn):
            try:
                return fn(conn)
            except _Refuse as e:
                return {"__refuse__": e}
        out, err = h.read(run)
        if err is not None:
            return None, err
        if isinstance(out, dict) and "__refuse__" in out:
            return None, out["__refuse__"].response()
        return out, None

    @app.post("/api/account/access-reviews")
    async def create_review(request: Request):
        if unavailable():
            return unavailable()
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - CREATE_BODY:
            return _bad(400, "unknown field: " + sorted(set(body) - CREATE_BODY)[0])
        name, kind, sid = body.get("name"), body.get("scope_kind"), body.get("scope_id")
        if not all(isinstance(v, str) for v in (name, kind, sid)) or not SCOPE_ID.match(sid):
            return _bad(400, "name, scope_kind and scope_id are required")
        try:
            due = parse_due(body.get("due_at"))
        except ValueError:
            return _bad(422, "due_at must be an ISO date or time")

        def plan(conn):
            actor = actor_of(conn)
            dept = store.department_of(conn, sid) if kind == "workspace" else ""
            scope = {"kind": kind, "id": sid, "department_id": dept}
            first = store.create_check(actor, scope, name, [])
            if not first["allowed"]:
                raise _Refuse(STATUS.get(first["reason"], 422), first["reason"])
            if not store.scope_exists(conn, org, kind, sid):
                raise _Refuse(404, "scope_not_found")
            items: list = []
            for rows in snapshot_rows(conn):
                got = store.create_check(actor, scope, name, rows)
                items.extend(got["items"])
                if len(items) > store.MAX_ITEMS:
                    raise _Refuse(422, "scope_too_large")
            if not items:
                raise _Refuse(422, "nothing_to_review")
            return {"name": first["name"], "items": items}
        try:
            got, err = await run_in_threadpool(guarded, plan)
        except RuntimeError as e:
            return core_failed(e)
        if err is not None:
            return err
        review_id = store.new_review_id()
        failed = await strict(request, "access_review_create", review_id,
                              f"name={got['name'][:60]} scope={kind}:{sid} items={len(got['items'])}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            store.insert_review(conn, org, review_id, got["name"], kind, sid, due, actor, got["items"])
            return store.get_review(conn, org, review_id)
        out, replicas, err = await run_in_threadpool(h.write, apply)
        if err is not None:
            return err
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=201, content={"ok": True, "review": out})

    # ── read ──

    @app.get("/api/account/access-reviews")
    async def list_reviews():
        if unavailable():
            return unavailable()

        def fn(conn):
            rows = store.list_reviews(conn, org)
            refs = [store.with_lineage(conn, r) for r in rows]
            ok = set(store.visible(actor_of(conn), refs))
            return {"reviews": [r for r in rows if r["id"] in ok]}
        try:
            out, err = await run_in_threadpool(guarded, fn)
        except RuntimeError as e:
            return core_failed(e)
        return err or out

    @app.get("/api/account/access-reviews/{review_id}")
    async def get_review(review_id: str):
        if unavailable():
            return unavailable()
        if not REVIEW_ID.match(review_id):
            return _bad(404, "review_not_found")

        def fn(conn):
            rev, err = load(conn, review_id)
            if err is not None:
                raise _Refuse(404, "review_not_found")
            return {"review": rev, "items": store.items(conn, review_id)}
        try:
            out, err = await run_in_threadpool(guarded, fn)
        except RuntimeError as e:
            return core_failed(e)
        return err or out

    # ── decide ──

    @app.put("/api/account/access-reviews/{review_id}/items/{item_id}")
    async def decide(review_id: str, item_id: str, request: Request):
        if unavailable():
            return unavailable()
        if not REVIEW_ID.match(review_id) or not ITEM_ID.match(item_id):
            return _bad(404, "review_not_found")
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - DECIDE_BODY or not isinstance(body.get("decision"), str):
            return _bad(400, "body is {decision, note?}")
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > 500 or any(ord(c) < 32 for c in note):
            return _bad(422, "note must be text of at most 500 characters")

        def plan(conn):
            rev, err = load(conn, review_id)
            if err is not None:
                raise _Refuse(404, "review_not_found")
            item = store.get_item(conn, review_id, item_id)
            if item is None:
                raise _Refuse(404, "item_not_found")
            got = store.decide_check(actor_of(conn), store.with_lineage(conn, rev), item["principal_id"], body["decision"])
            if not got["allowed"]:
                raise _Refuse(STATUS.get(got["reason"], 422), got["reason"])
            return item
        try:
            item, err = await run_in_threadpool(guarded, plan)
        except RuntimeError as e:
            return core_failed(e)
        if err is not None:
            return err
        failed = await strict(request, "access_review_decide", review_id,
                              f"item={item_id} principal={item['principal_id']} node={item['node_kind']}:{item['node_id']} "
                              f"decision={body['decision']}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            return {"ok": True} if store.set_decision(conn, review_id, item_id, body["decision"], actor, note) else None
        out, _replicas, err = await run_in_threadpool(h.write, apply)
        if err is not None:
            return err
        if out is None:
            return _Refuse(409, "review_closed").response()
        got, err = await run_in_threadpool(h.read, lambda conn: {
            "item": store.get_item(conn, review_id, item_id), "review": store.get_review(conn, org, review_id)})
        return err or {"ok": True, **got}

    # ── close ──

    @app.post("/api/account/access-reviews/{review_id}/close")
    async def close(review_id: str, request: Request):
        if unavailable():
            return unavailable()
        if not REVIEW_ID.match(review_id):
            return _bad(404, "review_not_found")

        def plan(conn):
            rev, err = load(conn, review_id)
            if err is not None:
                raise _Refuse(404, "review_not_found")
            got = store.close_check(actor_of(conn), store.with_lineage(conn, rev),
                                    store.core_items(store.items(conn, review_id)))
            if not got["allowed"]:
                raise _Refuse(STATUS.get(got["reason"], 422), got["reason"])
            return got
        try:
            got, err = await run_in_threadpool(guarded, plan)
        except RuntimeError as e:
            return core_failed(e)
        if err is not None:
            return err
        c = got["counts"]
        failed = await strict(request, "access_review_close", review_id,
                              f"pending={c['pending']} keep={c['keep']} remove={c['remove']}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            return {"ok": True} if store.close_review(conn, org, review_id, actor) else None
        out, _replicas, err = await run_in_threadpool(h.write, apply)
        if err is not None:
            return err
        if out is None:
            return _Refuse(409, "review_closed").response()
        rev, err = await run_in_threadpool(h.read, lambda conn: store.get_review(conn, org, review_id))
        return err or {"ok": True, "review": rev, "counts": got["counts"], "pending": got["pending"]}

    # ── apply ──

    def actor_facts_for_delegation(conn: Any) -> dict:
        return facts_of_actor(conn, h)

    def perform(conn: Any, actor: str, review_id: str, rev: dict, r: dict) -> dict:
        """One revocation in the caller's transaction: `{status, reason?, audit: (action, resource, detail)}`. The
        outcome is stored in the same transaction."""
        iid, who, kind, node = r["item_id"], r["principal"], r["node_kind"], r["node_id"]

        def done(status: str, audit_row: Optional[tuple], reason: str = "", applied: bool = True) -> dict:
            store.mark_outcome(conn, review_id, iid, status if not reason else f"{status}:{reason}", applied)
            return {"item_id": iid, "principal": who, "node_kind": kind, "node_id": node, "status": status,
                    "reason": reason, "audit": audit_row}

        if r["via"] == "ws_member":
            chg = wsr.member_change(ws_store.admin_ids(conn, node), who, None)
            if not chg["allowed"]:
                return done("failed", None, str(chg.get("reason") or "refused"), applied=False)
            if not ws_store.remove_member(conn, node, who, actor):
                return done("already_removed", None)
            return done("revoked", ("ws_member_remove", node, f"principal={who} review={review_id}"))
        if r["via"] == "custom_role":
            label = r["source"][len("custom:"):]
            mine = [a for a in custom_role_store.list_assignments(conn, org, principal_id=who)
                    if a["node_kind"] == kind and a["node_id"] == node and a["role_name"] == label]
            if not mine:
                return done("not_removable", None, "assigned_through_a_group_or_gone", applied=False)
            for a in mine:
                custom_role_store.remove_assignment(conn, org, a["id"])
            return done("revoked", ("role_assignment_changed", mine[0]["role_id"],
                                    f"op=remove principal={who} node={kind}:{node} review={review_id}"))
        if r["via"] == "delegation":
            rows = [d for d in delegation_store.listing(conn, org)
                    if d["principal_id"] == who and d["role"] == r["role"] and d["scope_kind"] == kind and d["scope_id"] == node]
            if not rows:
                return done("already_removed", None)
            lin = delegation_store.lineage(conn, org, kind, node)
            if lin is None:
                return done("failed", None, "scope_not_found", applied=False)
            v = delegation.decide(actor_facts_for_delegation(conn), "delegated.revoke", lin, target_role=rows[0]["role"])
            if not v["allowed"]:
                return done("failed", None, str(v.get("reason") or "refused"), applied=False)
            out = delegation_store.revoke(conn, org, rows[0]["delegation_id"], actor)
            return done("revoked", ("delegation_revoke", rows[0]["delegation_id"],
                                    delegation_store.detail(out, v.get("held_as") or "")[:900] + f" review={review_id}"))
        return done("failed", None, "unknown_route", applied=False)

    @app.post("/api/account/access-reviews/{review_id}/apply")
    async def apply_review(review_id: str, request: Request):
        if unavailable():
            return unavailable()
        if not REVIEW_ID.match(review_id):
            return _bad(404, "review_not_found")
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - {"dry_run"} or not isinstance(body.get("dry_run", False), bool):
            return _bad(400, "body is {dry_run?}")

        def plan(conn):
            rev, err = load(conn, review_id)
            if err is not None:
                raise _Refuse(404, "review_not_found")
            got = store.apply_check(actor_of(conn), store.with_lineage(conn, rev),
                                    store.core_items(store.items(conn, review_id)))
            if not got["allowed"]:
                raise _Refuse(STATUS.get(got["reason"], 422), got["reason"])
            return {"review": rev, "plan": got}
        try:
            got, err = await run_in_threadpool(guarded, plan)
        except RuntimeError as e:
            return core_failed(e)
        if err is not None:
            return err
        p, rev = got["plan"], got["review"]
        summary = {"revocations": p["revocations"], "needs_idp_change": p["needs_idp_change"],
                   "not_removable": p["not_removable"], "skipped": p["skipped"]}
        if body.get("dry_run"):
            return {"ok": True, "dry_run": True, "review": rev, **summary}
        failed = await strict(request, "access_review_apply", review_id,
                              f"revoke={len(p['revocations'])} needs_idp_change={len(p['needs_idp_change'])} "
                              f"not_removable={len(p['not_removable'])}")
        if failed is not None:
            return failed
        results: list = []
        for r in p["revocations"]:
            out, replicas, err = await run_in_threadpool(h.write, lambda conn, actor, r=r: perform(conn, actor, review_id, rev, r), True)
            if err is not None:
                results.append({"item_id": r["item_id"], "principal": r["principal"], "node_kind": r["node_kind"],
                                "node_id": r["node_id"], "status": "failed", "reason": "write_failed"})
                continue
            row = {k: v for k, v in out.items() if k != "audit"}
            if out.get("audit"):
                await h.record(request, out["audit"][0], out["audit"][1], out["audit"][2], replicas)
            results.append(row)

        def mark(conn, _actor):
            for kind, rows in (("needs_idp_change", p["needs_idp_change"]), ("not_removable", p["not_removable"])):
                for r in rows:
                    why = r.get("group", "") if kind == "needs_idp_change" else r.get("reason", "")
                    store.mark_outcome(conn, review_id, r["item_id"], f"{kind}:{why}", False)
            return True
        if p["needs_idp_change"] or p["not_removable"]:
            _o, _rep, err = await run_in_threadpool(h.write, mark)
            if err is not None:
                return err
        for r in p["needs_idp_change"]:
            results.append({"item_id": r["item_id"], "principal": r["principal"], "node_kind": r["node_kind"],
                            "node_id": r["node_id"], "status": "needs_idp_change", "group": r.get("group", "")})
        for r in p["not_removable"]:
            results.append({"item_id": r["item_id"], "principal": r["principal"], "node_kind": r["node_kind"],
                            "node_id": r["node_id"], "status": "not_removable", "reason": r.get("reason", "")})
        custom_role_access.invalidate()
        fresh, err = await run_in_threadpool(h.read, lambda conn: {"review": store.get_review(conn, org, review_id),
                                                                    "items": store.items(conn, review_id)})
        return err or {"ok": True, "dry_run": False, "results": results, **fresh}
