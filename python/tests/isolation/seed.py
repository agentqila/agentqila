"""The isolation world (C3 R3 Task 12): a scratch Postgres database (never ccdb) with three workspaces whose names carry
markers, A and B in the default organization and C in a second one, and rows in every tenant table.

- Workspaces, members, tokens, projects, groups, catalogs, namespaces, assets, tool registrations, budgets, quotas, a
  connector, a gateway, an MCP server, runtime hosts, service principals and break-glass accounts are created by the
  real stores. Runs, spans, telemetry and usage come from the real proxy (`proxy/cc_proxy.py`, shared mode) over a fake
  upstream, one workspace token per user. Guard events and unattributed rows are inserted with the proxy's own SQL.
- Every tenant table (`rls.TENANCY`) that still has no row for a workspace gets one, built from the Task 8 inventory
  loop's row builder with this world's real workspace and org ids (`_fill`), so the role loop covers all of them.
- `World.api` is the dashboard in shared mode (in process), or any URL (`--base-url`: a balancer in front of dashboards
  that share this database, users file and token secret).

Nothing is written outside the scratch database and the caller's throwaway state directory."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

TAGS = ("a", "b", "c")
MARK = {"a": "ZZ_ALPHA_MARK", "b": "ZZ_BRAVO_MARK", "c": "ZZ_CHARLIE_MARK"}
ORG_OF = {"a": "org_default", "b": "org_default", "c": "org_two"}
ROOT = Path(__file__).resolve().parents[3]
PROVIDER_KEY = "sk-ant-isolation-provider-key"
RUNS_PER_USER = 2
REPLY = {"id": "msg_iso", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "output_tokens": 5}}
#: The principals every check acts as. {tag}_user is a member of its workspace, {tag}_admin its workspace admin;
#: `root` is the organization admin of the default org; `outsider` belongs to no workspace.
PRINCIPALS = tuple(f"{t}_{k}" for t in TAGS for k in ("user", "admin")) + ("root", "outsider")


@dataclass
class Tag:
    tag: str
    marker: str
    org: str
    workspace: str = ""
    catalog: str = ""
    namespace: str = ""
    asset: str = ""
    tool: str = ""
    project: str = ""
    group: str = ""
    connector: str = ""
    server: str = ""
    server_asset: str = ""
    gateway: str = ""
    agent: str = ""  # an A2A agent (cc_a2a_agents.agent_id)
    host: str = ""
    client: str = ""
    breakglass: str = ""
    runs: list = field(default_factory=list)  # attributed root runs (through the proxy)
    child: str = ""  # a subagent run of runs[0]
    model: str = ""  # a model id with usage recorded only on runs[0] (GET /api/models/{model}/series)
    finding: str = ""  # a finding key with state and an audit row in this workspace only (/api/findings/{key}/...);
    # not a marker itself (the routes echo the requested key): the audit row's reason carries the marker
    # objects added since the suite was written, one real row of each per workspace (or per organization), so a route
    # that takes the id is called with another workspace's real id (`_objects`)
    role: str = ""  # custom role (org level)
    assignment: str = ""  # role assignment of that role
    mapping: str = ""  # workload mapping onto this workspace
    dashboard: str = ""
    application: str = ""
    client_profile: str = ""  # a client profile mapped to this workspace (local attribution)
    department: str = ""  # a department of the workspace's organization
    workflow: str = ""
    version: str = ""
    experiment: str = ""
    profile_object: str = ""  # an assurance replay-profile record (object_id)
    span: str = ""  # a tool span of runs[0]
    reident: str = ""  # a re-identification request
    judge: str = ""  # a workspace-scope judge (judges and rules design 2026-11-21)
    judge_rule: str = ""  # a rule of the workspace
    collection: str = ""  # a metric collection of the workspace
    execution: str = ""  # a failed judge execution of the workspace (the retry route's id)
    test_set: str = ""  # a saved judge test set of the workspace
    connection: str = ""  # a model connection of the workspace (with a judge binding)
    import_id: str = ""  # a provider invoice import of the workspace's organization
    proposed_agent: str = ""  # an agent proposal (pending) on the workspace's application
    extra_markers: list = field(default_factory=list)  # names of the rows above that identify this workspace
    users: list = field(default_factory=list)
    token_ids: dict = field(default_factory=dict)  # principal -> workspace token id
    tokens: dict = field(default_factory=dict)  # principal -> the token itself (proxy requests)

    def names(self) -> list:
        """Every string that identifies this workspace's data in a response: ids and marker names."""
        out = [self.workspace, self.marker, self.catalog, self.namespace, self.asset, self.tool, self.project,
               self.group, self.connector, self.server, self.gateway, self.agent, self.host, self.client, self.breakglass,
               self.child, self.model, *self.runs, *self.users, *self.token_ids.values()]
        return sorted({x for x in out if x and len(x) >= 4})


class Reply:
    def __init__(self, status: int, content: bytes):
        self.status_code, self.content = status, content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.content or b"null")


class Api:
    """The dashboard as a principal sees it: in process (TestClient) or over HTTP (`base_url`)."""

    def __init__(self, app: Any, bearers: dict, base_url: str = ""):
        self.app, self.bearers, self.base_url = app, bearers, base_url.rstrip("/")
        self._client = None

    def _c(self):
        if self._client is None:
            if self.base_url:
                import httpx
                self._client = httpx.Client(base_url=self.base_url, timeout=60, follow_redirects=False)
            else:
                from _dash import remote_client
                self._client = remote_client(self.app)
        return self._client

    def call(self, who: str, method: str, path: str, workspace: Optional[str] = None, body: Any = None,
             headers: Optional[dict] = None) -> Reply:
        h = {"Authorization": "Bearer " + self.bearers[who], **(headers or {})}
        if workspace is not None:
            h["X-CC-Workspace"] = workspace
        kw = {"json": body} if body is not None else {}
        r = self._c().request(method, path, headers=h, **kw)
        return Reply(r.status_code, r.content)


@dataclass
class World:
    dsn: str
    tags: dict
    api: Api
    app: Any
    users: dict  # principal -> {"bearer", "role", "tag"}
    base_url: str = ""
    unattributed_run: str = ""
    cache: dict = field(default_factory=dict)  # results memo, per area
    #: Over `base_url`: headers sent with the stream's subscriptions and its push, so all of them reach one dashboard
    #: behind the balancer (Task 13 sends `x-scale-pin`); then a missing own event fails the check there too.
    stream_headers: dict = field(default_factory=dict)
    env_saved: dict = field(default_factory=dict)  # environment to restore on close()

    def ws(self, tag: str) -> str:
        return self.tags[tag].workspace

    def connect(self, **kw):
        import psycopg
        return psycopg.connect(self.dsn, **kw)

    def close(self) -> None:
        for k, v in self.env_saved.items():  # the keys the dashboard needed while the checks ran (`build`)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for db in getattr(getattr(self.app, "state", None), "demo_dbs", []):
            try:
                db._pool.close()
            except Exception:  # noqa: BLE001
                pass


# --- the database -----------------------------------------------------------------------------------------------------

def apply_schemas(dsn: str) -> None:
    """Every schema the code creates (the Task 8 inventory test's list) in the scratch database."""
    import psycopg
    import test_rls_inventory_pg as inv
    with psycopg.connect(dsn, autocommit=True) as c:
        inv.apply_all_schemas(c)


class _Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        out = json.dumps(REPLY).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def _payload(text: str) -> dict:
    return {"model": "claude-opus-5-5", "max_tokens": 64, "stream": False,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "messages": [{"role": "user", "content": text}]}


def _proxy_runs(dsn: str, senders: dict) -> int:
    """RUNS_PER_USER runs per sender through the real proxy (shared mode, fake upstream), one session each. Returns the
    number of runs sent. The proxy module is loaded fresh and configured only through its environment (restored)."""
    import psycopg
    from context_compiler.runs import SESSION_HEADERS
    keys = ("CC_PROXY_NO_DB", "CC_PROXY_DSN", "CC_UPSTREAM", "ANTHROPIC_API_KEY", "CC_PROXY_PROMPT_SCORING",
            "CC_PROXY_OTEL", "CC_INSTALL_MODE", "CC_VAULT")
    saved = {k: os.environ.get(k) for k in keys}
    servers, proxy = [], None
    try:
        up = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
        servers.append(up)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        os.environ.pop("CC_PROXY_NO_DB", None)
        os.environ.update({"CC_PROXY_DSN": dsn, "CC_UPSTREAM": "http://%s:%d" % up.server_address[:2],
                           "ANTHROPIC_API_KEY": PROVIDER_KEY, "CC_PROXY_PROMPT_SCORING": "0", "CC_PROXY_OTEL": "0",
                           "CC_INSTALL_MODE": "shared"})
        if str(ROOT / "proxy") not in sys.path:
            sys.path.insert(0, str(ROOT / "proxy"))  # cc_proxy imports its sibling modules (cc_runs, ...)
        spec = importlib.util.spec_from_file_location("cc_proxy_isolation_suite", ROOT / "proxy" / "cc_proxy.py")
        proxy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(proxy)
        if proxy.INSTALL_MODE != "shared" or proxy.IDENTITY is None:
            raise RuntimeError("the proxy did not start in shared mode with a token resolver")
        if not proxy.IDENTITY.resolvers[0].listener.wait_healthy(10):
            raise RuntimeError("the revocation listener did not start")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        sent = 0
        for name, token in senders.items():
            for i in range(RUNS_PER_USER):
                c = http.client.HTTPConnection(*srv.server_address[:2], timeout=30)
                try:
                    c.request("POST", "/v1/messages", body=json.dumps(_payload(f"{name} task {i + 1}")).encode(),
                              headers={"Content-Type": "application/json", "anthropic-version": "2023-06-01",
                                       "User-Agent": "claude-cli/2.1.291 (external, cli)", "x-api-key": token,
                                       SESSION_HEADERS[0]: str(uuid.uuid4())})
                    r = c.getresponse()
                    r.read()
                finally:
                    c.close()
                if r.status != 200:
                    raise RuntimeError(f"the proxy answered {r.status} to {name}")
                sent += 1
        end = time.monotonic() + 30
        while time.monotonic() < end:  # every run attributed and every row written
            if proxy.trace_writer.drain(0) and proxy.pg_sink.flush(1):
                with psycopg.connect(dsn) as conn:
                    if conn.execute("SELECT COUNT(*) FROM cc_run_workspaces").fetchone()[0] >= sent:
                        return sent
            time.sleep(0.05)
        raise RuntimeError("the proxy did not finish writing its runs")
    finally:
        for s in servers:
            s.shutdown()
        if proxy is not None:
            if proxy.IDENTITY is not None:
                proxy.IDENTITY.close()
            if proxy.pg_sink is not None:
                proxy.pg_sink.close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# --- the world ----------------------------------------------------------------------------------------------------------

def _stores(conn, tags: dict) -> None:
    """Everything the real stores can create for each workspace, with its marker in the names."""
    from context_compiler import catalog_store as store, connector_store, gateway_store, mcp_store, project_store
    from context_compiler import a2a_store, cost_store, idp_store, runtime_store, tool_access_store
    from context_compiler import workspace_store as ws
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_two', 'Second organization') "
                 "ON CONFLICT DO NOTHING")
    for t in tags.values():
        m = t.marker
        t.catalog = store.create_catalog(conn, f"{m}_catalog", "isolation")
        t.namespace = store.create_namespace(conn, t.catalog, f"{m}_schema", "isolation")
        t.asset = store.add_asset(conn, t.namespace, "prompt", f"{m}_prompt", f"{m} prompt", "isolation")
        t.tool = tool_access_store.register_tool(conn, t.namespace, "tool", f"{m}_tool", f"{m} tool", "isolation")
        t.server_asset = store.add_asset(conn, t.namespace, "mcp_server", f"{m}_mcp", f"{m} mcp", "isolation")
        t.workspace = ws.create_workspace(conn, f"{m} workspace", f"{m} description",
                                          [{"catalog": t.catalog, "access": "read_write"}], t.namespace,
                                          [f"{t.tag}_user"], [f"{t.tag}_admin"], False, "isolation")
        for p in (f"{t.tag}_user", f"{t.tag}_admin"):
            store.set_grant(conn, p, t.catalog, "content", "isolation")
        t.project = project_store.create_project(conn, t.workspace, f"{m} project",
                                                 [f"{t.tag}_user"], [t.catalog], "isolation")
        t.group = ws.create_group(conn, f"{m} group", "isolation")
        ws.add_group_member(conn, t.group, f"{t.tag}_user", "isolation")
        cost_store.put_budget(conn, t.workspace, 100, 80, "warn", "isolation")
        ws.put_quota(conn, t.workspace, {"rpm": 600}, "isolation")
        runtime_store.set_runtime(conn, t.workspace, {"placement": "proxy_or_embedded"}, "isolation")
        t.host = f"host_{t.tag}_iso"
        runtime_store.upsert_host(conn, {"host_id": t.host, "workspace_id": t.workspace,
                                        "principal_id": f"{t.tag}_user", "sdk_language": "python",
                                        "sdk_version": "1.0", "core_build": "iso", "bundle_version": 1})
        t.connector = connector_store.create_connector(conn, f"{m}_connector", "https://adb-iso.example.net",
                                                       f"{m}_client", "env:CC_DBX_ISO", "isolation")
        t.server = mcp_store.create_server(conn, t.server_asset, "https://mcp.example.com/mcp", actor="isolation")
        t.gateway = gateway_store.create_gateway(conn, ORG_OF[t.tag], {
            "name": f"{m}_gateway", "kind": "litellm", "base_url": "https://gw.example.com",
            "admin_url": "https://gw.example.com"}, "isolation")
        agent_asset = store.add_asset(conn, t.namespace, "agent", f"{m}_agent", f"{m} agent", "isolation")
        t.agent = a2a_store.create_agent(conn, agent_asset, "https://agent.example.com/.well-known/agent-card.json",
                                         actor="isolation")
        t.client = idp_store.create_service_principal(conn, f"{m}_service", "isolation")["client_id"]
        t.breakglass = f"{t.tag}_user"
        for pid, k in ((f"{t.tag}_user", "user"), (f"{t.tag}_admin", "admin")):
            tok = ws.create_token(conn, t.workspace, pid, f"{m} {k} laptop", 30, None, actor=pid)
            t.token_ids[pid] = tok["token_id"]
            t.tokens[pid] = tok["token"]
    # the second organization: C's workspace and everything it owns move there (the stores create in the default org)
    c = tags["c"]
    from context_compiler import department_store  # a workspace maps to a department of its own organization
    conn.execute("DELETE FROM cc_workspace_departments WHERE workspace_id = %s", (c.workspace,))
    conn.execute("UPDATE cc_workspaces SET org_id = 'org_two' WHERE workspace_id = %s", (c.workspace,))
    department_store.assign(conn, "org_two", c.workspace, department_store.default_department(conn, "org_two"), "isolation")
    conn.execute("UPDATE cc_catalogs SET org_id = 'org_two' WHERE catalog_id = %s", (c.catalog,))
    cat = connector_store.catalog_id_for(c.connector)
    conn.execute("UPDATE cc_catalogs SET org_id = 'org_two' WHERE catalog_id = %s", (cat,))
    for t in tags.values():
        idp_store.set_break_glass(conn, f"{t.tag}_user", True, "isolation")


_OBJECT_ENV = {"CC_WORKFLOW_VERSION_KEY": "11" * 32, "CC_ENCRYPTION_KEY": "22" * 32, "CC_ASSURANCE_SIGNING_KEY": "33" * 32,
               "CC_PRIVACY_MODE": "standard"}
CLIENT_PROFILES = {"a": "claude_code", "b": "codex", "c": "embedded_sdk"}


def _objects(conn, tags: dict) -> None:
    """One real row per workspace (or organization) of every object a route takes an id of that the stores above do not
    create: custom role and assignment, workload mapping, dashboard, application, client-profile mapping, department,
    workflow version and experiment, assurance record, tool span, re-identification request. Built by the real stores
    (or, where no store call is cheap, the table's own insert), with the workspace marker in the names."""
    from context_compiler import application_store, custom_role_store, department_store, dashboard_store
    from context_compiler import key_management, local_attribution, privacy_mode, workflow_store, workload_store
    from context_compiler.assurance_service import Service
    key_management.set_ring(None)
    privacy_mode.set_resolver(privacy_mode.PrivacyResolver())
    try:
        local_attribution.ensure_schema(conn)
        custom_role_store.ensure_schema(conn)
        conn.execute(workflow_store.SCHEMA_SQL)
        snapshot = {"schema": 1, "messages": [{"role": "user", "content": "iso prompt"},
                                              {"role": "assistant", "content": "iso answer"}],
                    "events": [], "configuration": {"policy_version": "policy-v1", "model": "iso-model"}, "case": None}
        for t in tags.values():
            m = t.marker
            org = ORG_OF[t.tag]
            role = {"id": custom_role_store.new_role_id(), "name": f"{m}_role", "slug": f"{m.lower()}_role",
                    "description": f"{m} role", "level": "workspace", "actions": ["read"]}
            custom_role_store.insert_role(conn, org, role, "isolation")
            t.role = role["id"]
            t.assignment = custom_role_store.add_assignment(conn, org, t.role, f"{t.tag}_user", "workspace", t.workspace,
                                                            "isolation")
            principal = conn.execute("SELECT principal_id FROM cc_service_credentials WHERE client_id = %s",
                                     (t.client,)).fetchone()[0]
            t.mapping = workload_store.create(conn, {"provider": "oidc", "match": f"{m}-subject",
                                                     "issuer": f"https://issuer-{t.tag}.example.com",
                                                     "audience": f"{m}-audience", "principal_id": principal,
                                                     "workspace_id": t.workspace}, "isolation")["mapping_id"]
            t.dashboard = dashboard_store.create(conn, t.workspace, "overview", f"{m} dashboard", None, None,
                                                 "isolation")["id"]
            t.application = application_store.create(conn, t.workspace, {"name": f"{m}_application",
                                                     "client_profile": CLIENT_PROFILES[t.tag]}, "isolation")["application_id"]
            t.client_profile = CLIENT_PROFILES[t.tag]
            local_attribution.set_mapping(conn, t.client_profile, t.workspace, sorted(CLIENT_PROFILES.values()),
                                          "isolation")
            t.department = department_store.create(conn, org, {"name": f"{m} department",
                                                   "description": f"{m} department"}, "isolation")["id"]
            store = workflow_store.Store(conn, t.workspace)
            t.workflow = str(uuid.uuid4())
            row = store.append(t.workflow, None, snapshot, f"{t.tag}_author", capture_content=True)
            t.version = row["version_id"]
            store.review(t.workflow, t.version, f"{t.tag}_reviewer")
            report = {"workflow_reference": {"workflow_id": t.workflow, "version_id": t.version, "digest": row["digest"]},
                      "output": f"{m} experiment"}
            t.experiment = store.experiment(t.workflow, t.version, row["digest"], report, f"{t.tag}_author")["experiment_id"]
            t.profile_object = Service(conn, t.workspace).propose(
                "replay_profile", {"origin": "adapter", "image": "sha256:" + "a" * 64, "timeout_s": 5},
                "isolation")["object_id"]
            if t.runs:
                t.span = str(uuid.uuid4())
                conn.execute("INSERT INTO cc_spans (span_id, run_id, agent_id, kind, name, command_head, start_time) "
                             "VALUES (%s, %s, %s, 'tool', %s, %s, NOW())",
                             (t.span, t.runs[0], f"{t.tag}_agent", f"{m}_toolcall", f"{m}_cmd"))
            t.reident = str(uuid.uuid4())
            conn.execute("INSERT INTO cc_reident_requests (id, workspace_id, requested_by, reason, subject_pseudonym, "
                         "status, expires_at) VALUES (%s, %s, %s, %s, %s, 'requested', NOW() + INTERVAL '7 days')",
                         (t.reident, t.workspace, f"{t.tag}_user", f"{m} reident reason", "p_" + t.tag * 8))
            t.judge, t.judge_rule, t.collection = (f"j_{t.tag}_{uuid.uuid4().hex[:10]}", f"r_{t.tag}_{uuid.uuid4().hex[:10]}",
                                                   f"c_{t.tag}_{uuid.uuid4().hex[:10]}")
            conn.execute("INSERT INTO cc_judges (judge_id, slug, name, description, scope_kind, scope_id, org_id, workspace_id, "
                         "owner, latest_version, created_by) VALUES (%s, %s, %s, %s, 'workspace', %s, %s, %s, %s, 1, 'isolation')",
                         (t.judge, f"{m.lower()}_judge", f"{m} judge", f"{m} judge description", t.workspace, org, t.workspace,
                          f"{t.tag}_user"))
            conn.execute("INSERT INTO cc_judge_versions (judge_id, version, state, body, created_by) "
                         "VALUES (%s, 1, 'draft', %s::jsonb, 'isolation')", (t.judge, json.dumps({"prompt": f"{m} judge prompt"})))
            conn.execute("INSERT INTO cc_judge_collections (collection_id, slug, name, description, scope_kind, scope_id, org_id, "
                         "workspace_id, owner, latest_version, created_by) VALUES (%s, %s, %s, %s, 'workspace', %s, %s, %s, %s, 1, "
                         "'isolation')", (t.collection, f"{m.lower()}_collection", f"{m} collection", f"{m} collection description",
                                          t.workspace, org, t.workspace, f"{t.tag}_user"))
            conn.execute("INSERT INTO cc_judge_collection_versions (collection_id, version, state, members, created_by) "
                         "VALUES (%s, 1, 'draft', %s::jsonb, 'isolation')", (t.collection, json.dumps([])))
            conn.execute("INSERT INTO cc_judge_rules (rule_id, name, scope_kind, scope_id, org_id, workspace_id, sample_pct, "
                         "target_kind, target_id, target_version, daily_cap_usd, created_by, updated_by) VALUES "
                         "(%s, %s, 'workspace', %s, %s, %s, 10, 'judge', %s, 1, 1, 'isolation', 'isolation')",
                         (t.judge_rule, f"{m} judge rule", t.workspace, org, t.workspace, t.judge))
            conn.execute("INSERT INTO cc_coverage_daily (org_id, workspace_id, scope_kind, scope_id, application_id, day, governed, "
                         "detail) VALUES (%s, %s, 'workspace', %s, %s, CURRENT_DATE, 7, %s::jsonb)",
                         (org, t.workspace, t.workspace, t.application, json.dumps({"bypass": {f"bypass:{m}.example/v1:fw": 1}})))
            conn.execute("INSERT INTO cc_coverage_targets (id, org_id, scope_kind, scope_id, workspace_id, target_pct, updated_by) "
                         "VALUES (%s, %s, 'workspace', %s, %s, 90, 'isolation')",
                         (f"cov_{t.tag}_{uuid.uuid4().hex[:10]}", org, t.workspace, t.workspace))
            t.test_set = f"ts_{t.tag}_{uuid.uuid4().hex[:10]}"
            conn.execute("INSERT INTO cc_judge_test_sets (set_id, workspace_id, judge_id, name, items, created_by) "
                         "VALUES (%s, %s, %s, %s, %s::jsonb, 'isolation')",
                         (t.test_set, t.workspace, t.judge, f"{m} test set", json.dumps([{"input": f"{m} test item"}])))
            t.connection = f"mc_{t.tag}_{uuid.uuid4().hex[:10]}"
            conn.execute("INSERT INTO cc_model_connections (connection_id, name, provider, endpoint, data_class, scope_kind, "
                         "scope_id, org_id, workspace_id, created_by, updated_by) VALUES (%s, %s, 'ollama', %s, 'local', "
                         "'workspace', %s, %s, %s, 'isolation', 'isolation')",
                         (t.connection, f"{m} connection", f"http://{m.lower()}-models.example", t.workspace, org, t.workspace))
            conn.execute("INSERT INTO cc_model_bindings (binding_id, role, connection_id, model, scope_kind, scope_id, org_id, "
                         "workspace_id, created_by, updated_by) VALUES (%s, 'judge', %s, %s, 'workspace', %s, %s, %s, "
                         "'isolation', 'isolation')",
                         (f"mb_{t.tag}_{uuid.uuid4().hex[:10]}", t.connection, f"{m}-judge-model", t.workspace, org, t.workspace))
            t.import_id = "inv_" + uuid.uuid4().hex[:16]
            conn.execute("INSERT INTO cc_invoice_imports (import_id, org_id, provider, file_name, file_sha256, imported_by) "
                         "VALUES (%s, %s, 'openai', %s, %s, 'isolation')",
                         (t.import_id, org, f"{m}_invoice.csv", uuid.uuid4().hex))
            t.proposed_agent = f"{t.tag}_proposed_agent"
            conn.execute("INSERT INTO cc_agent_proposals (workspace_id, application_id, agent, framework) "
                         "VALUES (%s, %s, %s, 'iso-framework')", (t.workspace, t.application, t.proposed_agent))
            t.execution = str(conn.execute(
                "INSERT INTO cc_judge_executions (workspace_id, judge_id, judge_version, trigger, state, agent) "
                "VALUES (%s, %s, 1, 'manual', 'failed', %s) RETURNING execution_id", (t.workspace, t.judge, f"{m}_judge_agent")
            ).fetchone()[0])
            t.extra_markers = [role["name"], t.role, t.assignment, t.mapping, f"{m}-subject", f"{m}-audience",
                               t.dashboard, f"{m} dashboard", t.application, t.department,
                               f"{m} department", t.judge, t.judge_rule, t.collection, f"{m} judge", f"{m} judge rule",
                               f"{m} collection", t.workflow, t.version, t.experiment, f"{m} experiment",
                               t.profile_object, t.span, f"{m}_toolcall", f"{m}_cmd", t.reident, f"{m} reident reason",
                               t.test_set, f"{m} test set", f"{m} test item", t.connection, f"{m} connection",
                               f"{m.lower()}-models.example", f"{m}-judge-model", t.import_id, f"{m}_invoice.csv",
                               t.proposed_agent]
    finally:
        key_management.set_ring(None)
        privacy_mode.set_resolver(privacy_mode.PrivacyResolver())


def _users(app, tags: dict) -> dict:
    from context_compiler.dashboard.auth import create_token
    users = {}
    plan = [(f"{t}_user", "operator", t) for t in TAGS] + [(f"{t}_admin", "operator", t) for t in TAGS]
    plan += [("root", "admin", ""), ("outsider", "viewer", "")]
    for name, role, tag in plan:
        # the users file keeps one record per name: the same name across runs of the suite is a new throwaway state
        try:
            app.state.users.delete_user(name)
        except Exception:  # noqa: BLE001
            pass
        app.state.users.create_user(name, uuid.uuid4().hex + "Aa1!", role)
        users[name] = {"bearer": create_token(name, role), "role": role, "tag": tag}
    return users


def _guard_and_unattributed(conn, tags: dict) -> str:
    """One guard event per workspace on its first run and on its subagent (marker in the message); an unattributed run
    with its own guard event, a legacy vault row and an org-wide advisor action."""
    for t in tags.values():
        child = str(uuid.uuid4())
        conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title) VALUES (%s, %s, %s)",
                     (child, t.runs[0], f"{t.marker} subagent"))
        t.child = child
        t.model = f"iso-model-{t.tag}"
        t.finding = f"iso-finding:{t.tag}"
        conn.execute("INSERT INTO cc_finding_state (workspace_id, finding_key, status, reason, evidence) "
                     "VALUES (%s, %s, 'dismissed', %s, 'e1')", (t.workspace, t.finding, f"{t.marker} dismissed"))
        conn.execute("INSERT INTO cc_finding_audit (workspace_id, finding_key, action, from_status, to_status, reason, evidence) "
                     "VALUES (%s, %s, 'dismiss', 'open', 'dismissed', %s, 'e1')", (t.workspace, t.finding, f"{t.marker} dismissed"))
        conn.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id, request_id) "
                     "VALUES ('', %s, 10, 5, %s, %s)", (t.model, t.runs[0], str(uuid.uuid4())))
        for rid, who in ((t.runs[0], "run"), (child, "subagent")):
            conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message) "
                         "VALUES (%s, %s, 'session_usd', 'warn', %s)", (rid, t.runs[0], f"{t.marker} {who} warn"))
    orphan = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, title) VALUES (%s, 'ZZ_NOBODY_MARK unattributed')", (orphan,))
    conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message) "
                 "VALUES (%s, %s, 'session_usd', 'warn', 'ZZ_NOBODY_MARK warn')", (orphan, orphan))
    conn.execute("INSERT INTO cc_pii_vault (conversation_id, token, encrypted_value) "
                 "VALUES ('cc_content', 'ZZ_NOBODY_MARK', 'x') ON CONFLICT DO NOTHING")
    conn.execute("INSERT INTO cc_advisor_actions (finding_key, rule, discriminator, run_id, note) "
                 "VALUES ('ZZ_NOBODY_MARK', 'r', 'd', NULL, 'org wide') ON CONFLICT DO NOTHING")
    return orphan


def _fill(conn, tags: dict) -> list:
    """A row in every tenant table that has none for a workspace yet: the Task 8 inventory loop's builder, pointed at this
    world's workspaces and organizations. Returns the tables that got rows."""
    import test_rls_inventory_pg as inv
    from context_compiler import rls
    real_ids = inv._ids
    tables = [t for t in rls.tenant_tables() if conn.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is not None]

    def ids(tag):
        base = dict(real_ids(tag))
        t = tags[tag]
        base.update({"workspace_id": t.workspace, "org_id": ORG_OF[tag]})
        return base

    inv._ids = ids
    filled = []
    try:
        for table in inv._fk_order(conn, tables):
            for tag in TAGS:
                values = inv.row_values(conn, table, tag)
                row = conn.execute(inv.insert_sql(table, values, on_conflict=True), values).fetchone()
                if row:
                    filled.append(table)
                for extra in inv.EXTRA_ROWS.get(table, ()):
                    more = {**values, **{k: (v(tag) if callable(v) else v) for k, v in extra.items()}}
                    conn.execute(inv.insert_sql(table, more, on_conflict=True), more)
    finally:
        inv._ids = real_ids
    return sorted(set(filled))


def build(dsn: str, *, base_url: str = "", proxy: bool = True, out=lambda *_: None,
          stream_headers: Optional[dict] = None) -> World:
    """The world on an empty scratch database `dsn`. The throwaway dashboard state (users file, token secret) must already
    be set in the environment (tests/_isolate does this for every test process)."""
    import psycopg
    from _isolate import ensure_throwaway, in_real_state
    from context_compiler import rls
    from context_compiler import workspace_store as ws
    from context_compiler.dashboard import security, server
    ensure_throwaway()  # users file and token secret in a throwaway directory, never the real ~/.context-compiler
    for path in (security.users_path(), security.secret_path()):
        if in_real_state(path):
            raise RuntimeError(f"refusing to seed users into {path}: the dashboard state must be a throwaway one")
    apply_schemas(dsn)
    tags = {t: Tag(t, MARK[t], ORG_OF[t]) for t in TAGS}
    prior = {k: os.environ.get(k) for k in ("CC_INSTALL_MODE", "CC_VAULT")}
    # the workflow, encryption and assurance keys a deployment has: the workflow and assurance routes need them to
    # answer at all (without them every read of a version answers 503, which would hide a leak); restored by close()
    env_saved = {k: os.environ.get(k) for k in _OBJECT_ENV}
    os.environ.update({"CC_INSTALL_MODE": "shared", "CC_VAULT": "0"})
    built = False
    try:
        proxy_status, server._proxy_status = server._proxy_status, lambda: {"reachable": False}
        get_db, opened = server._get_db, []
        server._get_db = lambda *a, **kw: (lambda db: opened.append(db) or db)(get_db(*a, **kw))
        try:
            app = server.create_app(dsn)
        finally:
            server._proxy_status, server._get_db = proxy_status, get_db
        app.state.demo_dbs = [db for db in opened if db is not None]
        users = _users(app, tags)
        with psycopg.connect(dsn) as conn:
            ws.mirror_users(conn, [(n, u["role"], True) for n, u in users.items()], complete=False)
            _stores(conn, tags)
            conn.commit()
        out(f"stores: {len(tags)} workspaces")
        if proxy:
            senders = {n: t.tokens[n] for t in tags.values() for n in (f"{t.tag}_user", f"{t.tag}_admin")}
            out(f"proxy: {_proxy_runs(dsn, senders)} runs")
        with psycopg.connect(dsn) as conn:
            rows = conn.execute("SELECT run_id::text, workspace_id FROM cc_run_workspaces ORDER BY 1").fetchall()
            for t in tags.values():
                t.runs = [r for r, w in rows if w == t.workspace]
                t.users = [f"{t.tag}_user", f"{t.tag}_admin"]
            orphan = _guard_and_unattributed(conn, tags) if proxy else ""
            os.environ.update(_OBJECT_ENV)  # after the proxy runs: the proxy must not capture workflows or content
            _objects(conn, tags)
            filled = _fill(conn, tags)
            rls.ensure_roles(conn)  # tables the proxy and the stores created after the dashboard started
            conn.commit()
        out(f"filler rows in {len(filled)} tables")
        built = True
    finally:
        if not built:
            for k, v in env_saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        for k, v in prior.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    api = Api(app, {n: u["bearer"] for n, u in users.items()}, base_url)
    return World(dsn, tags, api, app, users, base_url, orphan, stream_headers=dict(stream_headers or {}), env_saved=env_saved)
