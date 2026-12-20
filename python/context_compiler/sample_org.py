"""The sample organization (`agentqila demo org [--remove] [--force]`, `GET/POST/DELETE /api/account/sample-org`).

A made-up company, "Acme Corp (sample)", so the hierarchy (Organization > Department > Workspace) has something real-looking to show:
three departments, four workspaces, six people who cannot sign in (catalog principals only), and per workspace some runs with costs and
guard warnings plus a monthly budget. Works on a shared install and on a single-user install that has the workspaces UI.

Thin: the dataset and the "is this install empty enough" rule are Rust (`cc_policy::sample_org`, through `_core.sample_org_*_json`).
This module gathers counts and names, writes the rows through the existing stores in ONE transaction (the caller's; nothing here commits
except the CLI and the API wrapper) with an audit row, and registers every row it made in `cc_sample_rows` so that removal deletes
exactly those and nothing else. Every sample run has client `sample`, a title starting `Sample:`, and its own workspace, so a client
filter or a workspace filter keeps it apart from real traffic. See docs/superpowers/specs/2026-11-23-sample-org.md.

Never touches ~/.context-compiler or a running dashboard: the CLI talks only to the database named by `--dsn` or CC_METRICS_DSN.
"""
from __future__ import annotations

import json
import os
import uuid
from typing import Any, Optional

from context_compiler import _core

ACTOR = "sample-org"
SAMPLE_CLIENT = "sample"
_NS = uuid.UUID("5f0a8c1e-6c1d-4a58-9a52-2d6c1e7a9b10")
SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_sample_rows (
 kind VARCHAR(24) NOT NULL,
 ref_id VARCHAR(255) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY (kind, ref_id)
);
"""
KINDS = ("delegation", "workspace", "catalog", "namespace", "department", "principal", "run")


class SampleError(ValueError):
    """The load or removal was refused or could not be done; `code` is a short stable word, the text says why."""

    def __init__(self, code: str, reason: str, forceable: bool = False):
        super().__init__(reason)
        self.code, self.reason, self.forceable = code, reason, forceable


def dataset() -> dict:
    return json.loads(_core.sample_org_dataset_json())


def run_id(key: str) -> str:
    """The sample run of `key`: a fixed id, so the registry and a re-run agree."""
    return str(uuid.uuid5(_NS, key))


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    # CREATE TABLE IF NOT EXISTS still needs CREATE on the schema, which the shared-mode tenant role (cc_tenant) never has: a request
    # that finds the table already there must not run it (the table is made at start-up by the schema owner)
    if _has_table(conn, "cc_sample_rows"):
        return
    conn.execute(SCHEMA)


def _has_table(conn: Any, name: str) -> bool:
    return bool(conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0])


def _ids(conn: Any, kind: str) -> list:
    return [r[0] for r in conn.execute("SELECT ref_id FROM cc_sample_rows WHERE kind = %s ORDER BY created_at, ref_id", (kind,)).fetchall()]


def _reg(conn: Any, kind: str, ref: str) -> None:
    conn.execute("INSERT INTO cc_sample_rows (kind, ref_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (kind, ref))


def counts(conn: Any) -> dict:
    """What is registered, per kind (departments, workspaces, people, runs)."""
    got = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM cc_sample_rows GROUP BY kind").fetchall()}
    return {"departments": got.get("department", 0), "workspaces": got.get("workspace", 0), "people": got.get("principal", 0), "runs": got.get("run", 0)}


def status(conn: Any) -> dict:
    """The status answer: whether the sample is present, what it creates, which ids are the sample's (so pages can badge them)."""
    ensure_schema(conn)
    n = conn.execute("SELECT COUNT(*) FROM cc_sample_rows").fetchone()[0]
    out = json.loads(_core.sample_org_status_json(json.dumps({"sample_rows": n, "counts": counts(conn)})))
    out["ids"] = {"departments": _ids(conn, "department"), "workspaces": _ids(conn, "workspace"), "principals": _ids(conn, "principal")}
    return out


def facts(conn: Any, mode: str, force: bool) -> dict:
    """The numbers the Rust rule decides on. Counts and names only."""
    from context_compiler import catalog
    org = catalog.ORG_DEFAULT
    ds = dataset()
    wnames = [w["name"] for w in ds["workspaces"]]
    dnames = [d["name"] for d in ds["departments"]]
    mine_w, mine_d = _ids(conn, "workspace"), _ids(conn, "department")
    mine_runs = _ids(conn, "run")
    taken_w = [r[0] for r in conn.execute("SELECT name FROM cc_workspaces WHERE org_id = %s AND lower(name) = ANY(%s) AND NOT (workspace_id = ANY(%s))",
                                          (org, [n.lower() for n in wnames], mine_w)).fetchall()]
    taken_d = [r[0] for r in conn.execute("SELECT name FROM cc_departments WHERE org_id = %s AND lower(name) = ANY(%s) AND NOT (department_id = ANY(%s))",
                                          (org, [n.lower() for n in dnames], mine_d)).fetchall()]
    total_runs = conn.execute("SELECT COUNT(*) FROM cc_runs").fetchone()[0] if _has_table(conn, "cc_runs") else 0
    real_runs = max(0, int(total_runs) - len(mine_runs))
    in_targets = 0
    if _has_table(conn, "cc_run_workspaces"):
        in_targets = conn.execute("SELECT COUNT(*) FROM cc_run_workspaces r JOIN cc_workspaces w ON w.workspace_id = r.workspace_id "
                                  "WHERE w.org_id = %s AND lower(w.name) = ANY(%s) AND NOT (r.run_id::text = ANY(%s))",
                                  (org, [n.lower() for n in wnames], mine_runs)).fetchone()[0]
    xw = conn.execute("SELECT COUNT(*) FROM cc_workspaces WHERE org_id = %s AND status = 'active' AND workspace_id <> 'ws_default' AND NOT (workspace_id = ANY(%s))",
                      (org, mine_w)).fetchone()[0]
    xd = conn.execute("SELECT COUNT(*) FROM cc_departments WHERE org_id = %s AND status = 'active' AND NOT is_default AND NOT (department_id = ANY(%s))",
                      (org, mine_d)).fetchone()[0]
    return {"mode": mode, "force": bool(force), "sample_rows": conn.execute("SELECT COUNT(*) FROM cc_sample_rows").fetchone()[0],
            "name_collisions": taken_d + taken_w, "real_runs_in_targets": int(in_targets), "real_runs": real_runs,
            "extra_workspaces": int(xw), "extra_departments": int(xd)}


def plan(conn: Any, mode: str, force: bool = False) -> dict:
    ensure_schema(conn)
    return json.loads(_core.sample_org_plan_json(json.dumps(facts(conn, mode, force))))


def _audit(conn: Any, actor: str, action: str, new: dict) -> None:
    from context_compiler import cost_store
    cost_store._audit(conn, actor, action, "sample-org", None, new)


def create(conn: Any, mode: str, force: bool = False, actor: str = ACTOR) -> dict:
    """Load the sample in the caller's transaction (the caller commits). Returns `{"action", "made", ...}`: `present` when already loaded
    (nothing changed). Raises SampleError when refused. Idempotent."""
    from context_compiler import catalog, catalog_store as store, delegation_store, department_store
    from context_compiler import workspace_store as wstore
    ensure_schema(conn)
    decision = plan(conn, mode, force)
    if decision["action"] == "refuse":
        raise SampleError(decision["code"], decision["reason"], bool(decision.get("forceable")))
    if decision["action"] == "present":
        return {"action": "present", "made": {}, "note": decision.get("reason", "")}
    org = catalog.ORG_DEFAULT
    ds = dataset()
    # made at start-up by catalog_store.ensure_schema; their DDL (CREATE ... IF NOT EXISTS) needs CREATE on the schema, which a
    # shared-mode request (the cc_tenant role) does not have, so a request only runs it when the table is really missing
    if not _has_table(conn, "cc_departments"):
        department_store.ensure_schema(conn)
    if not _has_table(conn, "cc_delegations"):
        delegation_store.ensure_schema(conn)
    dept: dict = {}
    for d in ds["departments"]:
        did = department_store.create(conn, org, {"name": d["name"], "description": d["description"]}, actor)["id"]
        dept[d["name"]] = did
        _reg(conn, "department", did)
    people = [p["id"] for p in ds["people"]]
    wstore.mirror_users(conn, [(p, "viewer", True) for p in people], complete=False, actor=actor)
    for p in people:
        _reg(conn, "principal", p)
    wsid: dict = {}
    for w in ds["workspaces"]:
        cat = store.create_catalog(conn, f"Sample {w['name']} catalog", actor)
        ns = store.create_namespace(conn, cat, f"Sample {w['name']} namespace", actor)
        _reg(conn, "catalog", cat)
        _reg(conn, "namespace", ns)
        admins = [p["id"] for p in ds["people"] if p["role"] == "workspace_admin" and p["target"] == w["name"]]
        members = [p["id"] for p in ds["people"] if p["role"] == "member" and p["target"] == w["name"]]
        wid = wstore.create_workspace(conn, w["name"], w["description"], [{"catalog": cat, "access": "read_write"}], ns, members, admins, False, actor,
                                      department_id=dept[w["department"]])
        wsid[w["name"]] = wid
        _reg(conn, "workspace", wid)
        ids = []
        for r in w["runs"]:
            rid = run_id(r["key"])
            ids.append(rid)
            _reg(conn, "run", rid)
            days = int(r["days_ago"])
            conn.execute("""INSERT INTO cc_runs (run_id, title, client, provider, model, cost_usd, input_tokens, output_tokens, requests, turns, warned,
                                                 started_at, ended_at)
                            VALUES (%s, %s, %s, 'anthropic', %s, %s, %s, %s, 3, 3, %s, NOW() - make_interval(days => %s), NOW() - make_interval(days => %s))
                            ON CONFLICT DO NOTHING""",
                         (rid, r["title"], SAMPLE_CLIENT, w["model"], r["cost_usd"], r["input_tokens"], r["output_tokens"], 1 if r["warning"] else 0, days, days))
            conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (rid, wid, actor))
            conn.execute("INSERT INTO cc_llm_usage (run_id, model, input_tokens, output_tokens, created_at) VALUES (%s, %s, %s, %s, NOW() - make_interval(days => %s))",
                         (rid, w["model"], r["input_tokens"], r["output_tokens"], days))
            if r["warning"]:
                conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message, usd, created_at) "
                             "VALUES (%s, %s, 'session_usd', 'warn', %s, %s, NOW() - make_interval(days => %s))",
                             (rid, rid, f"Sample: {r['warning']}", r["cost_usd"], days))
        store.assign_runs(conn, ns, ids, actor)
    for p in ds["people"]:
        if p["role"] == "department_admin":
            out = delegation_store.create(conn, org, {"principal_id": p["id"], "role": "department_admin", "scope_kind": "department",
                                                      "scope_id": dept[p["target"]]}, actor, "admin")
            _reg(conn, "delegation", out["delegation_id"])
        elif p["role"] == "member" and p["id"] == "sample-sam-ortiz":
            wstore.set_member(conn, wsid[p["target"]], p["id"], "viewer", actor)
    from context_compiler import cost_store
    for w in ds["workspaces"]:
        b = w["budget"]
        cost_store.put_budget(conn, wsid[w["name"]], b["limit_usd"], b["warn_pct"], b["enforce"], actor)
    made = counts(conn)
    _audit(conn, actor, "sample_org.load", {"made": made, "forced": bool(decision.get("forced"))})
    return {"action": "create", "made": made, "blend": bool(decision.get("blend")), "note": decision.get("note", "")}


def remove(conn: Any, actor: str = ACTOR) -> dict:
    """Delete exactly the rows the registry lists, in the caller's transaction (the caller commits). Returns the counts removed."""
    from context_compiler import catalog, catalog_store as store
    from context_compiler import workspace_store as wstore
    ensure_schema(conn)
    org = catalog.ORG_DEFAULT
    gone = {"workspaces": 0, "departments": 0, "people": 0, "runs": 0, "catalogs": 0}
    present = counts(conn)
    deleg = _ids(conn, "delegation")
    if deleg:
        conn.execute("DELETE FROM cc_delegations WHERE delegation_id = ANY(%s)", (deleg,))
    runs = _ids(conn, "run")
    for wid in _ids(conn, "workspace"):
        if conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (wid,)).fetchone():
            wstore.delete_workspace(conn, wid, actor)
            gone["workspaces"] += 1
    for t in ("cc_guard_events", "cc_llm_usage", "cc_run_namespaces", "cc_run_workspaces", "cc_runs"):
        if runs and _has_table(conn, t):
            n = conn.execute(f"DELETE FROM {t} WHERE run_id::text = ANY(%s)", (runs,)).rowcount  # noqa: S608 - fixed table names
            if t == "cc_runs":
                gone["runs"] = int(n or 0)
    for ns in _ids(conn, "namespace"):
        row = conn.execute("SELECT name FROM cc_namespaces WHERE namespace_id = %s", (ns,)).fetchone()
        if row:
            store.delete_node(conn, ns, row[0], actor)
    for cat in _ids(conn, "catalog"):
        row = conn.execute("SELECT name FROM cc_catalogs WHERE catalog_id = %s", (cat,)).fetchone()
        if row and store.delete_node(conn, cat, row[0], actor).get("deleted"):
            gone["catalogs"] += 1
    ids = _ids(conn, "department")
    if ids:
        gone["departments"] = int(conn.execute("DELETE FROM cc_departments WHERE org_id = %s AND department_id = ANY(%s)", (org, ids)).rowcount or 0)
    people = _ids(conn, "principal")
    if people:
        gone["people"] = int(conn.execute("DELETE FROM cc_principals WHERE principal_id = ANY(%s)", (people,)).rowcount or 0)
    conn.execute("DELETE FROM cc_sample_rows")
    if any(present.values()):
        _audit(conn, actor, "sample_org.remove", {"removed": gone})
    return gone


# -- the CLI ----------------------------------------------------------------------------------------------------------

def _mode() -> str:
    return "shared" if os.environ.get("CC_INSTALL_MODE", "") == "shared" else "local"


def run(args: Any, out: Any = print) -> int:
    """`demo org` / `demo levels`: exit 0 done, 1 refused or failed, 2 usage."""
    dsn = (getattr(args, "dsn", None) or os.environ.get("CC_METRICS_DSN") or "").strip()
    if not dsn:
        out("demo org: name the database with --dsn or CC_METRICS_DSN")
        return 2
    try:
        import psycopg
        from context_compiler import catalog_store as store
        from context_compiler.metrics.postgres import SCHEMA_SQL
        conn = psycopg.connect(dsn)
    except Exception as e:  # noqa: BLE001
        out(f"demo org: the database could not be reached ({type(e).__name__})")
        return 1
    try:
        if getattr(args, "remove", False):
            ensure_schema(conn)
            gone = remove(conn)
            conn.commit()
            out("sample organization removed: " + ", ".join(f"{v} {k}" for k, v in gone.items()))
            return 0
        conn.execute(SCHEMA_SQL)
        store.ensure_schema(conn)
        conn.commit()
        res = create(conn, _mode(), bool(getattr(args, "force", False)))
        conn.commit()
        if res["action"] == "present":
            out("sample organization: already present, nothing changed")
        else:
            out("sample organization created: " + ", ".join(f"{v} {k}" for k, v in res["made"].items()))
            if res.get("note"):
                out(res["note"])
        out("The people cannot sign in; sign in as an organization admin and use View as to see each role. Remove it all with: agentqila demo org --remove")
        return 0
    except SampleError as e:
        conn.rollback()
        out(f"demo org: {e.reason}" + ("" if not e.forceable else " (add --force)"))
        return 1
    except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
        conn.rollback()
        out(f"demo org: failed ({type(e).__name__}); nothing was committed")
        return 1
    finally:
        conn.close()
