"""Access review campaigns (access plan, phase E): the tables, the row functions and the carrier to the Rust rules
(`cc_catalog::access_reviews`, through `_core.catalog_effective_access`). No rule lives here: who may create, decide,
close or apply, what a snapshot holds, which items may be revoked and which must change in the identity provider are
the core's answers; a failed answer raises RuntimeError and the caller refuses (a failed decision is never an allow).

Tables (additive, `IF NOT EXISTS`, applied by `catalog_store.ensure_schema`; both carry `org_id`, so RLS classifies
them like `cc_role_assignments`):

- `cc_access_reviews(review_id, org_id, name, scope_kind, scope_id, status, due_at, created_by, created_at, closed_at,
  closed_by)`: a campaign over one scope (org, department or workspace); `status` is `open` or `closed`.
- `cc_access_review_items(item_id, review_id, org_id, principal_id, node_kind, node_id, role_at_snapshot,
  source_at_snapshot, decision, decided_by, decided_at, applied, note, outcome)`: one person on one node as it was when
  the campaign started; `decision` is `pending`, `keep` or `remove`; `outcome` is what apply did (`revoked`,
  `needs_idp_change:<group>`, `not_removable:<why>`, `failed:<why>`, empty before apply)."""
from __future__ import annotations

import json
import secrets
from typing import Any, Optional

from context_compiler import _core

MAX_ROWS = 1000
MAX_ITEMS = 20000

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_access_reviews (
    review_id  VARCHAR(40) PRIMARY KEY,
    org_id     VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    name       VARCHAR(120) NOT NULL,
    scope_kind VARCHAR(16) NOT NULL CHECK (scope_kind IN ('org', 'department', 'workspace')),
    scope_id   VARCHAR(64) NOT NULL,
    status     VARCHAR(16) NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    due_at     TIMESTAMPTZ,
    created_by VARCHAR(255) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at  TIMESTAMPTZ,
    closed_by  VARCHAR(255)
);
CREATE INDEX IF NOT EXISTS idx_access_reviews_org ON cc_access_reviews(org_id, created_at);
CREATE TABLE IF NOT EXISTS cc_access_review_items (
    item_id             VARCHAR(40) PRIMARY KEY,
    review_id           VARCHAR(40) NOT NULL REFERENCES cc_access_reviews(review_id) ON DELETE CASCADE,
    org_id              VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    principal_id        VARCHAR(255) NOT NULL,
    node_kind           VARCHAR(16) NOT NULL CHECK (node_kind IN ('org', 'department', 'workspace', 'namespace')),
    node_id             VARCHAR(64) NOT NULL,
    role_at_snapshot    VARCHAR(120) NOT NULL,
    source_at_snapshot  VARCHAR(160) NOT NULL,
    decision            VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending', 'keep', 'remove')),
    decided_by          VARCHAR(255),
    decided_at          TIMESTAMPTZ,
    applied             BOOLEAN NOT NULL DEFAULT FALSE,
    note                VARCHAR(500) NOT NULL DEFAULT '',
    outcome             VARCHAR(200) NOT NULL DEFAULT '',
    UNIQUE (review_id, principal_id, node_kind, node_id)
);
CREATE INDEX IF NOT EXISTS idx_access_review_items_review ON cc_access_review_items(review_id);
"""


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)


# --- the Rust rules ---------------------------------------------------------------------------------------------------

def _call(request: dict) -> dict:
    try:
        out = json.loads(_core.catalog_effective_access(json.dumps(request)))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("the access core could not answer") from e
    if out.get("ok") is not True:
        raise RuntimeError("the access core refused the request: " + str(out.get("error")))
    return out


def visible(actor: dict, reviews: list) -> list:
    """The ids of `reviews` (`[{id, scope_kind, scope_id, department_id}]`) whose owner scope `actor` administers."""
    return list(_call({"op": "review_visible", "actor": actor, "reviews": reviews})["visible"])


def create_check(actor: dict, scope: dict, name: str, rows: list) -> dict:
    """`{allowed, reason?, name?, items?}`: the snapshot of `rows` inside `scope`."""
    return _call({"op": "review_create", "actor": actor, "scope": scope, "name": name, "rows": rows})


def decide_check(actor: dict, review: dict, principal: str, decision: str) -> dict:
    return _call({"op": "review_decide", "actor": actor, "review": review, "item": {"principal": principal},
                  "decision": decision})


def close_check(actor: dict, review: dict, items: list) -> dict:
    """`{allowed, reason?, counts, pending}`."""
    return _call({"op": "review_close", "actor": actor, "review": review, "items": items})


def apply_check(actor: dict, review: dict, items: list) -> dict:
    """`{allowed, reason?, revocations, needs_idp_change, not_removable, skipped}`."""
    return _call({"op": "review_apply", "actor": actor, "review": review, "items": items})


# --- rows -------------------------------------------------------------------------------------------------------------

def new_review_id() -> str:
    return "rev_" + secrets.token_hex(12)


def new_item_id() -> str:
    return "ari_" + secrets.token_hex(12)


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


_REVIEW_COLS = """r.review_id, r.name, r.scope_kind, r.scope_id, r.status, r.due_at, r.created_by, r.created_at,
    r.closed_at, r.closed_by,
    (SELECT COUNT(*) FROM cc_access_review_items i WHERE i.review_id = r.review_id),
    (SELECT COUNT(*) FROM cc_access_review_items i WHERE i.review_id = r.review_id AND i.decision <> 'pending'),
    (SELECT COUNT(*) FROM cc_access_review_items i WHERE i.review_id = r.review_id AND i.decision = 'remove')"""


def _review(r: tuple) -> dict:
    total, decided, remove = int(r[10]), int(r[11]), int(r[12])
    return {"id": r[0], "name": r[1], "scope_kind": r[2], "scope_id": r[3], "status": r[4], "due_at": _iso(r[5]),
            "created_by": r[6], "created_at": _iso(r[7]), "closed_at": _iso(r[8]), "closed_by": r[9],
            "progress": {"total": total, "decided": decided, "pending": total - decided, "remove": remove}}


def department_of(conn: Any, workspace_id: str) -> str:
    r = conn.execute("SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s", (workspace_id,)).fetchone()
    return (r[0] or "") if r else ""


def with_lineage(conn: Any, review: dict) -> dict:
    """The review as the core takes it: `{id, scope_kind, scope_id, department_id, status}`."""
    dept = department_of(conn, review["scope_id"]) if review["scope_kind"] == "workspace" else ""
    return {"id": review["id"], "scope_kind": review["scope_kind"], "scope_id": review["scope_id"],
            "department_id": dept, "status": review["status"]}


def list_reviews(conn: Any, org: str) -> list:
    return [_review(r) for r in conn.execute(
        f"SELECT {_REVIEW_COLS} FROM cc_access_reviews r WHERE r.org_id = %s ORDER BY r.created_at DESC, r.review_id LIMIT %s",
        (org, MAX_ROWS)).fetchall()]


def get_review(conn: Any, org: str, review_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {_REVIEW_COLS} FROM cc_access_reviews r WHERE r.org_id = %s AND r.review_id = %s",
                     (org, review_id)).fetchone()
    return _review(r) if r else None


def scope_exists(conn: Any, org: str, kind: str, scope_id: str) -> bool:
    if kind == "org":
        return conn.execute("SELECT 1 FROM cc_organizations WHERE org_id = %s AND org_id = %s", (org, scope_id)).fetchone() is not None
    table, col = {"department": ("cc_departments", "department_id"), "workspace": ("cc_workspaces", "workspace_id")}.get(kind, (None, None))
    return bool(table) and conn.execute(f"SELECT 1 FROM {table} WHERE org_id = %s AND {col} = %s", (org, scope_id)).fetchone() is not None


def insert_review(conn: Any, org: str, review_id: str, name: str, kind: str, scope_id: str, due_at: Optional[str],
                  actor: str, items: list) -> None:
    conn.execute(
        """INSERT INTO cc_access_reviews (review_id, org_id, name, scope_kind, scope_id, due_at, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""", (review_id, org, name, kind, scope_id, due_at, actor))
    for i in items:
        conn.execute(
            """INSERT INTO cc_access_review_items (item_id, review_id, org_id, principal_id, node_kind, node_id,
                   role_at_snapshot, source_at_snapshot) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT DO NOTHING""",
            (new_item_id(), review_id, org, i["principal"], i["node_kind"], i["node_id"], str(i["role"])[:120],
             str(i["source"])[:160]))


def _item(r: tuple) -> dict:
    return {"id": r[0], "principal_id": r[1], "node_kind": r[2], "node_id": r[3], "role": r[4], "source": r[5],
            "decision": r[6], "decided_by": r[7], "decided_at": _iso(r[8]), "applied": bool(r[9]), "note": r[10],
            "outcome": r[11]}


_ITEM_COLS = """item_id, principal_id, node_kind, node_id, role_at_snapshot, source_at_snapshot, decision, decided_by,
    decided_at, applied, note, outcome"""


def items(conn: Any, review_id: str, limit: int = MAX_ITEMS) -> list:
    return [_item(r) for r in conn.execute(
        f"SELECT {_ITEM_COLS} FROM cc_access_review_items WHERE review_id = %s ORDER BY principal_id, node_kind, node_id LIMIT %s",
        (review_id, limit)).fetchall()]


def get_item(conn: Any, review_id: str, item_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {_ITEM_COLS} FROM cc_access_review_items WHERE review_id = %s AND item_id = %s",
                     (review_id, item_id)).fetchone()
    return _item(r) if r else None


def set_decision(conn: Any, review_id: str, item_id: str, decision: str, actor: str, note: str) -> bool:
    """Only while the review is open (the guard is in the statement too, so a close between check and write loses)."""
    return bool(conn.execute(
        """UPDATE cc_access_review_items i SET decision = %s, decided_by = %s, decided_at = NOW(), note = %s
           WHERE i.review_id = %s AND i.item_id = %s
             AND EXISTS (SELECT 1 FROM cc_access_reviews r WHERE r.review_id = i.review_id AND r.status = 'open')""",
        (decision, actor, note, review_id, item_id)).rowcount)


def close_review(conn: Any, org: str, review_id: str, actor: str) -> bool:
    return bool(conn.execute(
        "UPDATE cc_access_reviews SET status = 'closed', closed_at = NOW(), closed_by = %s "
        "WHERE org_id = %s AND review_id = %s AND status = 'open'", (actor, org, review_id)).rowcount)


def mark_outcome(conn: Any, review_id: str, item_id: str, outcome: str, applied: bool) -> None:
    conn.execute("UPDATE cc_access_review_items SET outcome = %s, applied = %s WHERE review_id = %s AND item_id = %s",
                 (outcome[:200], applied, review_id, item_id))


def core_items(rows: list) -> list:
    """Stored items as the core takes them."""
    return [{"id": r["id"], "principal": r["principal_id"], "node_kind": r["node_kind"], "node_id": r["node_id"],
             "role": r["role"], "source": r["source"], "decision": r["decision"], "applied": r["applied"]} for r in rows]
