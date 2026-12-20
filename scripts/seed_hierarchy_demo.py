#!/usr/bin/env python3
"""Seed a SCRATCH database with a demo organization hierarchy, so the dashboard's Org > Department > Workspace and
Org > Catalog > Namespace > Asset views can be tried in shared mode.

Everything goes through the product's own stores (catalog_store, department_store, workspace_store, application_store,
telemetry_rules, the dashboard's UserStore); no table is invented. It is offline (only the scratch Postgres) and
idempotent: a second run finds each item by name and changes nothing.

What it seeds (see docs/hierarchy-demo.md):
  organization   Acme Corp (the install's single organization, org_default, renamed)
  departments    Engineering, Customer Support (+ General, the default one the migration creates)
  workspaces     eng-prod, eng-dev (Engineering); support-bot (Customer Support)
  data tree      Customer Data (tickets, billing); Engineering Data (code-review, incidents); a few assets each
  bindings       eng-prod, eng-dev -> Engineering Data; support-bot -> Customer Data; members get read on the runs schema
  users          demo-admin (admin), eng-lead (operator, workspace admin of eng-*), support-agent (viewer, member of
                 support-bot), privacy-custodian (custodian, member of support-bot), privacy-custodian-2 (custodian)
  applications   one per workspace (eng-prod embedded, eng-dev proxy, support-bot both)
  policy         a department evaluation policy on Engineering
  telemetry      support-bot: mode aggregate_only, min group size 3 (privacy audit row written)
  runs           a few runs with spend per workspace, attributed to a workspace, a person and a namespace

Passwords are generated here for NEW users only and printed once to stdout; they are never written to a file (the
user store keeps scrypt hashes). Re-running leaves existing users' passwords alone (--reset-passwords makes new ones).

Environment:
  CC_HIER_DEMO_ADMIN_DSN  libpq DSN of a privileged user on the lab server, any database (e.g. postgresql://demo:...@127.0.0.1:5548/postgres)
  CC_HIER_DEMO_DB         scratch database name (default cc_hier_demo; must start with cc_hier_demo)
  CC_DASHBOARD_USERS_PATH where the demo's user store lives (default <temp>/cc_hier_demo/dashboard-users.json)
Run from the repo root:  python scripts/seed_hierarchy_demo.py
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

ACTOR = "demo-seed"
ORG = "org_default"
ORG_NAME = "Acme Corp"
FORBIDDEN_PORTS = {"5432", "8741"}  # the live database / dashboard: never

# name, dashboard role, workspaces: {workspace: ws_role}
USERS = (
    ("demo-admin", "admin", {}),
    ("eng-lead", "operator", {"eng-prod": "admin", "eng-dev": "admin"}),
    ("support-agent", "viewer", {"support-bot": "user"}),
    ("privacy-custodian", "custodian", {"support-bot": "user"}),
    ("privacy-custodian-2", "custodian", {}),
    # personas: a viewer account plus a delegated scope (see DELEGATIONS)
    ("eng-dept-admin", "viewer", {}),
    ("support-app-owner", "viewer", {"support-bot": "user"}),
    ("auditor", "viewer", {}),
    ("finance-analyst", "viewer", {"finance-reports": "user"}),
)
# user, delegation role, scope kind, scope name (department name or "<workspace>/<application>"; org: ignored)
DELEGATIONS = (
    ("eng-dept-admin", "department_admin", "department", "Engineering"),
    ("support-app-owner", "application_owner", "application", "support-bot/ticket-triage"),
    ("auditor", "auditor", "org", ""),
)
DEPARTMENTS = (("Engineering", "Product engineering teams"), ("Customer Support", "Support and success teams"),
               ("Finance", "Finance and planning"))
# workspace, department, description, catalog, runs namespace, application (name, environment, profile, mode), person
WORKSPACES = (
    ("eng-prod", "Engineering", "Engineering production", "Engineering Data", "incidents",
     ("review-assistant", "production", "sdk", "embedded"), "eng-lead"),
    ("eng-dev", "Engineering", "Engineering development", "Engineering Data", "code-review",
     ("review-assistant", "development", "claude_code", "proxy"), "eng-lead"),
    ("support-bot", "Customer Support", "Support assistant", "Customer Data", "tickets",
     ("ticket-triage", "production", "sdk", "both"), "support-agent"),
    ("finance-reports", "Finance", "Monthly finance reporting", "Customer Data", "billing",
     ("report-writer", "production", "sdk", "embedded"), "finance-analyst"),
    ("finance-forecast", "Finance", "Forecast experiments", "Customer Data", "billing",
     ("forecaster", "development", "claude_code", "proxy"), "finance-analyst"),
)
CATALOGS = (
    ("Customer Data", (("tickets", (("dataset", "ticket-archive", "Closed support tickets"),
                                    ("prompt", "triage-prompt", "Ticket triage prompt"))),
                       ("billing", (("dataset", "invoices", "Invoice records"),
                                    ("policy", "refund-policy", "Refund rules"))))),
    ("Engineering Data", (("code-review", (("dataset", "review-comments", "Review history"),
                                          ("agent", "review-agent", "Reviews pull requests"))),
                          ("incidents", (("dataset", "postmortems", "Incident postmortems"),
                                         ("skill", "triage-runbook", "On-call runbook"))))),
)
POLICY = {"schema_version": 1, "defaults": {"enabled": True},
          "permissions": {"judge_content": False, "sample_rate": 0.25},
          "requirements": {"metrics": {"groundedness": {"threshold": 0.8}, "answer_relevancy": {"threshold": 0.7}}}}
RUN_MODELS = (("claude-sonnet-5-5", 0.42), ("claude-haiku-4-5", 0.06), ("claude-opus-5-5", 1.35))


def _admin_dsn_and_scratch(db: str) -> tuple:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    admin = os.environ.get("CC_HIER_DEMO_ADMIN_DSN", "").strip()
    if not admin:
        sys.exit("set CC_HIER_DEMO_ADMIN_DSN to a privileged DSN of the lab server (never the live database)")
    if str(conninfo_to_dict(admin).get("port", "5432")) in FORBIDDEN_PORTS:
        sys.exit("refusing: that port belongs to the live stack")
    if not db.startswith("cc_hier_demo"):
        sys.exit("the scratch database name must start with cc_hier_demo")
    return make_conninfo(admin, dbname="postgres"), make_conninfo(admin, dbname=db)


def create_database(admin_dsn: str, db: str) -> bool:
    import psycopg
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,)).fetchone():
            return False
        conn.execute(f'CREATE DATABASE "{db}"')
        return True


def seed_users(users, reset: bool) -> dict:
    """Create the local accounts; returns {username: password or None (existing, unchanged)}."""
    from context_compiler.dashboard.auth import Role
    issued = {}
    for name, role, _ in USERS:
        existing = users.get_user(name)
        if existing is None:
            issued[name] = secrets.token_urlsafe(15)
            users.create_user(name, issued[name], role)
            continue
        if existing.role != role:
            users.update_role(name, role)
        if reset:
            issued[name] = secrets.token_urlsafe(15)
            users.set_password(name, issued[name])
        else:
            issued[name] = None
    assert Role.CUSTODIAN == "custodian"
    return issued


def _one(conn, sql, args=()):
    row = conn.execute(sql, args).fetchone()
    return row[0] if row else None


def seed_org_and_departments(conn) -> dict:
    from context_compiler import catalog_store, department_store
    if _one(conn, "SELECT name FROM cc_organizations WHERE org_id = %s", (ORG,)) != ORG_NAME:
        catalog_store.rename(conn, ORG, ORG_NAME)
    ids = {}
    for name, description in DEPARTMENTS:
        did = _one(conn, "SELECT department_id FROM cc_departments WHERE org_id = %s AND lower(name) = lower(%s)",
                   (ORG, name))
        ids[name] = did or department_store.create(conn, ORG, {"name": name, "description": description}, ACTOR)["id"]
    return ids


def seed_data_tree(conn) -> dict:
    """{catalog name: (catalog_id, {namespace name: namespace_id})}; a few assets per namespace."""
    from context_compiler import catalog_store
    tree = {}
    for cname, namespaces in CATALOGS:
        cid = _one(conn, "SELECT catalog_id FROM cc_catalogs WHERE org_id = %s AND name = %s", (ORG, cname)) \
            or catalog_store.create_catalog(conn, cname, ACTOR, ORG)
        nsids = {}
        for nname, assets in namespaces:
            nid = _one(conn, "SELECT namespace_id FROM cc_namespaces WHERE catalog_id = %s AND name = %s", (cid, nname)) \
                or catalog_store.create_namespace(conn, cid, nname, ACTOR)
            nsids[nname] = nid
            for kind, aname, description in assets:
                if not _one(conn, "SELECT 1 FROM cc_assets WHERE namespace_id = %s AND kind = %s AND name = %s",
                            (nid, kind, aname)):
                    catalog_store.add_asset(conn, nid, kind, aname, description, ACTOR)
        tree[cname] = (cid, nsids)
    return tree


def seed_workspaces(conn, departments: dict, tree: dict) -> dict:
    from context_compiler import application_store, department_store, workspace_store as ws
    out = {}
    for name, dept, description, cname, runs_ns, app, _person in WORKSPACES:
        cid, nsids = tree[cname]
        wid = _one(conn, "SELECT workspace_id FROM cc_workspaces WHERE org_id = %s AND name = %s", (ORG, name))
        if wid is None:
            wid = ws.create_workspace(conn, name, description, [{"catalog": cid, "access": "read_write"}],
                                      nsids[runs_ns], [], [], False, ACTOR)
        mapped = department_store.mapping(conn, wid)
        if mapped is None or mapped["department_id"] != departments[dept]:
            department_store.assign(conn, ORG, wid, departments[dept], ACTOR)
        out[name] = wid
        aname, env, profile, mode = app
        if not _one(conn, "SELECT 1 FROM cc_applications WHERE workspace_id = %s AND name = %s AND environment = %s",
                    (wid, aname, env)):
            application_store.create(conn, wid, {"name": aname, "environment": env, "client_profile": profile,
                                                 "integration_mode": mode}, ACTOR)
    # members and runs-schema read grants, once the users are mirrored into cc_principals
    for user, _role, memberships in USERS:
        for wname, ws_role in memberships.items():
            wid = out[wname]
            have = _one(conn, "SELECT ws_role FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s",
                        (wid, user))
            if have != ws_role:
                ws.set_member(conn, wid, user, ws_role, ACTOR)
    from context_compiler import catalog_store
    for name, _d, _desc, cname, runs_ns, _app, _p in WORKSPACES:
        nid = tree[cname][1][runs_ns]
        for member in [r[0] for r in conn.execute(
                "SELECT principal_id FROM cc_workspace_members m JOIN cc_principals p USING (principal_id) "
                "WHERE m.workspace_id = %s AND p.kind = 'user'", (out[name],)).fetchall()]:
            if not _one(conn, "SELECT 1 FROM cc_catalog_grants WHERE principal = %s AND scope_id = %s", (member, nid)):
                catalog_store.set_grant(conn, member, nid, "read", ACTOR)
    return out


def seed_delegations(conn, departments: dict, workspaces: dict) -> int:
    from context_compiler import delegation_store
    made = 0
    for user, role, kind, scope in DELEGATIONS:
        if kind == "org":
            sid = ORG
        elif kind == "department":
            sid = departments[scope]
        else:
            wname, aname = scope.split("/")
            sid = _one(conn, "SELECT application_id FROM cc_applications WHERE workspace_id = %s AND name = %s",
                       (workspaces[wname], aname))
        if _one(conn, "SELECT 1 FROM cc_delegations WHERE principal_id = %s AND role = %s AND scope_id = %s "
                "AND revoked_at IS NULL", (user, role, sid)):
            continue
        delegation_store.create(conn, ORG, {"principal_id": user, "role": role, "scope_kind": kind, "scope_id": sid},
                                ACTOR, "admin")
        made += 1
    return made


def seed_department_policy(conn, departments: dict) -> int:
    from context_compiler import department_store
    did = departments["Engineering"]
    current = department_store.policy(conn, ORG, did)
    from context_compiler.application_store import _configuration_core
    if current["policy"] != _configuration_core("policy_validate", POLICY)["policy"]:
        current = department_store.set_policy(conn, ORG, did, {"expected_version": current["policy_version"],
                                                               "policy": POLICY}, ACTOR)
    return current["policy_version"]


def seed_telemetry(conn, wid: str) -> str:
    from context_compiler import telemetry_rules as tr
    profile = tr.preset("standard")
    profile.update(mode="aggregate_only", min_group_size=3)
    bad = tr.save(conn, wid, profile, ACTOR)
    if bad:
        raise RuntimeError("telemetry profile refused: " + "; ".join(bad))
    return tr.digest(profile)


def seed_runs(conn, workspaces: dict, tree: dict) -> int:
    from context_compiler import catalog_store, workspace_store as ws
    now = datetime.now(timezone.utc)
    made = 0
    for name, _d, _desc, cname, runs_ns, _app, person in WORKSPACES:
        for i in range(6):
            rid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"cc-hier-demo/{name}/{i}"))
            if _one(conn, "SELECT 1 FROM cc_runs WHERE run_id = %s", (rid,)):
                continue
            model, unit = RUN_MODELS[i % len(RUN_MODELS)]
            started = now - timedelta(days=i + 1, hours=i)
            requests = 4 + i
            conn.execute(
                """INSERT INTO cc_runs (run_id, client, provider, title, model, models, started_at, ended_at, requests,
                       turns, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, cost_usd)
                   VALUES (%s, %s, 'anthropic', %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (rid, "claude_code" if name == "eng-dev" else "sdk", f"demo {name} task {i + 1}", model,
                 f'["{model}"]', started, started + timedelta(minutes=12 + i), requests, requests,
                 12000 * requests, 40000 * requests, 3000 * requests, 900 * requests, round(unit * requests, 4)))
            ws.attribute_run(conn, {"run_id": rid, "workspace": workspaces[name], "principal": person,
                                    "chain": [person], "unattributed": False})
            catalog_store.assign_runs(conn, tree[cname][1][runs_ns], [rid], ACTOR)
            made += 1
    return made


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--reset-passwords", action="store_true", help="give every demo user a new password")
    args = ap.parse_args()
    db = os.environ.get("CC_HIER_DEMO_DB", "cc_hier_demo").strip()
    admin_dsn, dsn = _admin_dsn_and_scratch(db)
    users_file = os.environ.get("CC_DASHBOARD_USERS_PATH", "").strip() or str(
        Path(tempfile.gettempdir()) / "cc_hier_demo" / "dashboard-users.json")
    os.environ["CC_DASHBOARD_USERS_PATH"] = users_file  # also what a shared-mode dashboard of this demo must use
    Path(users_file).parent.mkdir(parents=True, exist_ok=True)
    print(f"database {db}: {'created' if create_database(admin_dsn, db) else 'exists'}", file=sys.stderr)

    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import UserStore

    users = UserStore(Path(users_file))
    issued = seed_users(users, args.reset_passwords)
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1).close()  # the base run / trace tables, which the dashboard's own schema steps build on
    # The dashboard's own start-up path creates every schema (catalog, departments, runs, RLS) and mirrors the users.
    os.environ["CC_RLS_REQUIRED"] = "0"  # the seed itself needs no tenant role; the dashboard start sets it up
    dash = server._DashboardDB(dsn, users=users)
    dash.mirror_users(users, migrate=True)
    dash._pool.close()
    with psycopg.connect(dsn) as conn:
        departments = seed_org_and_departments(conn)
        tree = seed_data_tree(conn)
        workspaces = seed_workspaces(conn, departments, tree)
        seed_delegations(conn, departments, workspaces)
        policy_version = seed_department_policy(conn, departments)
        seed_telemetry(conn, workspaces["support-bot"])
        runs = seed_runs(conn, workspaces, tree)
        conn.commit()
    print(f"seeded: org {ORG_NAME}, departments {sorted(departments)}, workspaces {sorted(workspaces)}, "
          f"engineering policy v{policy_version}, new runs {runs}", file=sys.stderr)
    print(f"user store: {users_file}", file=sys.stderr)
    print("CREDENTIALS (shown once, not stored anywhere):")
    for name, role, _ in USERS:
        print(f"  {name:22s} {role:10s} " + (issued[name] if issued[name] else "(existing account: password unchanged)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
