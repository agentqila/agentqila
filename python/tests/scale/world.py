"""The seeded world of a scaling run, on an empty scratch database (never ccdb), made by the real stores.

- Organizations `org_default` and `org_two`; six workspaces: w1-w3 in the default org, w4-w6 in org_two. Each has a
  catalog with two schemas: `<w>_allowed` (tools `<w>_tool_a`, `<w>_tool_b`, granted `read` to both members) and
  `<w>_held` (tool `<w>_tool_x`, granted to nobody): two allowed and one withheld per workspace. Two members each
  (`<w>_u1`, `<w>_u2`, operator role) with a workspace token, and a project.
- Roles: w1, w2, w4, w5 carry the decision corpus (G1); w3 has a blocking budget of BUDGET_REQUESTS requests' price
  (G3); w6 has the 600 rpm quota (G6); w5 also has `w5_probe` (tool `w5_probe_tool`, granted to nobody at start: the
  grant changes of G5) and w4 is the quota-change workspace of G5.
- `def_u1`: a member of ws_default with a token (G9's ws_default session); `root`: the org admin (dashboard bearer).
- A revoked token of w1_u1 (the corpus's `revoked`), ten tokens of w2_u2 for the revocations (G4).
- One gateway (inbound, `asserted`, its service principal a member of w1) with a gateway key, and its assertion
  secret in the replicas' environment (G8b): `assertion()` signs a fresh one for w1_u1.
The harness process must already point the dashboard state at the run's throwaway directory (users file, token
secret); `build` refuses the real ~/.context-compiler."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from . import fake_provider, loadgen, replicas

WORKSPACES = ("w1", "w2", "w3", "w4", "w5", "w6")
ORG_TWO = ("w4", "w5", "w6")
BUDGET_WS, QUOTA_WS, PROBE_GRANT_WS, PROBE_QUOTA_WS, REVOKE_WS, GATEWAY_WS = "w3", "w6", "w5", "w4", "w2", "w1"
BUDGET_MODEL = "claude-opus-5-5"
BUDGET_REQUESTS = 100
QUOTA_RPM = 600
REVOKES = 10
ACTOR = "scale-test"


def request_price_micros(model: str = BUDGET_MODEL, usage: Optional[dict] = None) -> int:
    """The Rust price (cc_rules::spend) of one fake-provider reply, in micro-dollars."""
    from context_compiler import spend
    from context_compiler.llm_usage import usage_row
    row = usage_row(model, dict(usage or fake_provider.USAGE))
    group = {"key": "x", "model": model, "miss": False, "requests": 1, "billed": 1, "approx": 0,
             **{k: int(row.get(k, 0)) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                                                "cache_write_1h_tokens", "output_tokens")}}
    return round(spend.price([group])["x"]["cost_usd"] * 1e6)


@dataclass
class World:
    dsn: str
    workspaces: dict = field(default_factory=dict)   # label -> workspace id
    namespaces: dict = field(default_factory=dict)   # label -> namespace id (w1_allowed, w5_probe, ...)
    projects: dict = field(default_factory=dict)     # workspace label -> project id
    tokens: dict = field(default_factory=dict)       # identity label -> token
    revoked_token: str = ""
    revoke_tokens: list = field(default_factory=list)  # [(token, token_id)] of REVOKE_WS's u2 (G4)
    bearers: dict = field(default_factory=dict)      # dashboard user -> bearer
    gateway_id: str = ""
    gateway_key: str = ""
    budget_micros: int = 0
    price_micros: int = 0
    app: Any = None

    def creds(self, req: "loadgen.Req") -> dict:
        """The credential headers of a request's identity (the corpus's `revoked` / `unknown` included)."""
        if req.identity == "revoked":
            return {"x-api-key": self.revoked_token}
        if req.identity == "unknown":
            return {"x-api-key": "ccwt_" + "0123456789abcdef" + "_" + "Z" * 32}
        if req.identity == "gateway":
            return {"x-api-key": self.gateway_key}
        out = {"x-api-key": self.tokens[req.identity]}
        if req.headers.get("x-cc-project") == "@foreign":
            ws = loadgen.workspace_of(req.identity) or "def"
            other = next(w for w in loadgen.CORPUS_WORKSPACES if w != ws)
            out["x-cc-project"] = self.projects[other]
        return out

    def assertion(self, person: str = "w1_u1") -> str:
        """A freshly signed X-CC-Assertion (new nonce) for `person` in the gateway's workspace."""
        from context_compiler import gateway_core
        out = gateway_core.assert_sign(secret=gateway_core.secret_b64(replicas.ASSERT_SECRET), gw=self.gateway_id,
                                       sub=person, ws=self.workspaces[GATEWAY_WS], iat=int(time.time()))
        if not out.get("ok") or not isinstance(out.get("assertion"), str):
            raise RuntimeError("assertion not signed")
        return out["assertion"]

    def connect(self, **kw):
        import psycopg
        return psycopg.connect(self.dsn, **kw)

    def close(self) -> None:
        for db in getattr(getattr(self.app, "state", None), "scale_dbs", []):
            try:
                db._pool.close()
            except Exception:  # noqa: BLE001
                pass


def _app(dsn: str):
    """The dashboard app in process (runs the R2 migration and the role setup; holds the users store)."""
    from context_compiler.dashboard import server
    status, server._proxy_status = server._proxy_status, lambda: {"reachable": False}
    get_db, opened = server._get_db, []
    server._get_db = lambda *a, **kw: (lambda db: opened.append(db) or db)(get_db(*a, **kw))
    try:
        app = server.create_app(dsn)
    finally:
        server._proxy_status, server._get_db = status, get_db
    app.state.scale_dbs = [db for db in opened if db is not None]
    return app


def build(dsn: str, out=lambda *_: None) -> World:
    import psycopg
    from _isolate import in_real_state
    from context_compiler import catalog_store as store, cost_store, gateway_store, idp_store, project_store
    from context_compiler import tool_access_store
    from context_compiler import workspace_store as ws
    from context_compiler.dashboard import security
    from context_compiler.dashboard.auth import create_token
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for path in (security.users_path(), security.secret_path()):
        if in_real_state(path):
            raise RuntimeError(f"refusing to write {path}: the dashboard state must be a throwaway one")
    w = World(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        store.ensure_schema(conn)
        conn.commit()
    w.app = app = _app(dsn)
    users = [("root", "admin")] + [(f"{x}_u{i}", "operator") for x in WORKSPACES for i in (1, 2)] + \
        [("def_u1", "operator")]
    for name, role in users:
        try:
            app.state.users.delete_user(name)
        except Exception:  # noqa: BLE001
            pass
        app.state.users.create_user(name, uuid.uuid4().hex + "Aa1!", role)
        w.bearers[name] = create_token(name, role)
    w.price_micros = request_price_micros()
    with psycopg.connect(dsn) as conn:
        ws.mirror_users(conn, [(n, r, True) for n, r in users], complete=False)
        conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_two', 'Second organization') "
                     "ON CONFLICT DO NOTHING")
        for x in WORKSPACES:
            members = [f"{x}_u1", f"{x}_u2"]
            cat = store.create_catalog(conn, f"{x} catalog", ACTOR)
            allowed = store.create_namespace(conn, cat, f"{x}_allowed", ACTOR)
            held = store.create_namespace(conn, cat, f"{x}_held", ACTOR)
            w.namespaces[f"{x}_allowed"], w.namespaces[f"{x}_held"] = allowed, held
            a, b, xx = loadgen.tool_names(x)
            for ns, name in ((allowed, a), (allowed, b), (held, xx)):
                tool_access_store.register_tool(conn, ns, "tool", name, f"The {name} tool", ACTOR)
            wid = ws.create_workspace(conn, f"{x} workspace", "", [{"catalog": cat, "access": "read_write"}],
                                      allowed, members, [], False, ACTOR)
            w.workspaces[x] = wid
            for p in members:
                store.set_grant(conn, p, allowed, "read", ACTOR)
                w.tokens[p] = ws.create_token(conn, wid, p, f"{p} laptop", 30, None, actor=p)["token"]
            w.projects[x] = project_store.create_project(conn, wid, f"{x} project", members, [cat], ACTOR)
            if x in ORG_TWO:
                from context_compiler import department_store  # a workspace maps to a department of its own organization
                conn.execute("DELETE FROM cc_workspace_departments WHERE workspace_id = %s", (wid,))
                conn.execute("UPDATE cc_workspaces SET org_id = 'org_two' WHERE workspace_id = %s", (wid,))
                department_store.assign(conn, "org_two", wid, department_store.default_department(conn, "org_two"), ACTOR)
                conn.execute("UPDATE cc_catalogs SET org_id = 'org_two' WHERE catalog_id = %s", (cat,))
        # G5: a schema whose one tool nobody is granted at start (the grant changes flip it)
        cat5 = conn.execute("SELECT catalog_id FROM cc_namespaces WHERE namespace_id = %s",
                            (w.namespaces[f"{PROBE_GRANT_WS}_allowed"],)).fetchone()[0]
        probe = store.create_namespace(conn, cat5, f"{PROBE_GRANT_WS}_probe", ACTOR)
        w.namespaces[f"{PROBE_GRANT_WS}_probe"] = probe
        tool_access_store.register_tool(conn, probe, "tool", f"{PROBE_GRANT_WS}_probe_tool", "probe", ACTOR)
        # ws_default's member (G9)
        try:
            with conn.transaction():  # a savepoint: an existing membership leaves the rest of the world alone
                ws.set_member(conn, ws.WS_DEFAULT, "def_u1", "user", ACTOR)
        except Exception as e:  # noqa: BLE001 - already a member
            out(f"ws_default membership: {type(e).__name__} (kept)")
        w.tokens["def_u1"] = ws.create_token(conn, ws.WS_DEFAULT, "def_u1", "def laptop", 30, None,
                                             actor="def_u1")["token"]
        # the corpus's revoked token, and G4's ten
        rv = ws.create_token(conn, w.workspaces["w1"], "w1_u1", "revoked laptop", 30, None, actor="w1_u1")
        ws.revoke_token(conn, rv["token_id"], ACTOR, "revoked")
        w.revoked_token = rv["token"]
        for i in range(REVOKES):
            t = ws.create_token(conn, w.workspaces[REVOKE_WS], f"{REVOKE_WS}_u2", f"revoke {i}", 30, None,
                                actor=f"{REVOKE_WS}_u2")
            w.revoke_tokens.append((t["token"], t["token_id"]))
        # G3 budget, G6 quota
        # a budget limit has at most 2 decimals (cost_store.limit_usd): rounded up to the cent
        w.budget_micros = -(-BUDGET_REQUESTS * w.price_micros // 10_000) * 10_000
        cost_store.put_budget(conn, w.workspaces[BUDGET_WS], f"{w.budget_micros / 1e6:.2f}", 80, "block", ACTOR)
        ws.put_quota(conn, w.workspaces[QUOTA_WS], {"rpm": QUOTA_RPM}, ACTOR)
        # the inbound gateway (G8b)
        sp = idp_store.create_service_principal(conn, "scale gateway", ACTOR)["principal_id"]
        ws.set_member(conn, w.workspaces[GATEWAY_WS], sp, "user", ACTOR)
        w.gateway_id = gateway_store.create_gateway(conn, "org_default", {
            "name": "scale-edge", "kind": "litellm", "base_url": "https://gw.example.com",
            "admin_url": "https://gw.example.com", "inbound": True, "inbound_identity": "asserted",
            "principal_id": sp, "assertion_secret_ref": f"env:{replicas.ASSERT_ENV}"}, ACTOR)
        w.gateway_key = gateway_store.issue_gateway_key(conn, w.gateway_id, w.workspaces[GATEWAY_WS], "scale",
                                                        ACTOR)["token"]
        conn.commit()
    out(f"world: {len(w.workspaces)} workspaces in 2 organizations, {len(w.tokens)} tokens, gateway, budget "
        f"${w.budget_micros / 1e6:.2f} ({BUDGET_REQUESTS} requests), quota {QUOTA_RPM} rpm")
    return w
