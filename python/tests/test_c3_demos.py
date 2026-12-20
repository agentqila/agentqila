"""The C3 demos run from a clean checkout and pass (they assert their own decisions and clean up after
themselves). Demo 7 needs the attachments work (feat/attachments, stages 0-2) merged and skips until then."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import os
import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres

DEMO = Path(__file__).resolve().parents[2] / "demo" / "c3"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"c3_demo_{name}", DEMO / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@requires_postgres
def test_department_isolation_demo_passes_and_leaves_nothing_behind():
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("department_isolation").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: departments are isolated"
    assert not [l for l in lines if "[FAIL]" in l]
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_iso_%'").fetchall()
    assert left == []


@requires_postgres
def test_workspace_isolation_demo_passes_and_leaves_nothing_behind():
    """R2: two workspaces on one install, runs made through the proxy with workspace tokens: 0 rows of the other
    workspace on every workspace-scoped route, foreign run / token / workspace ids answer like missing ones, and
    two workspaces sharing ns_default do not see each other's node summary totals (runs, spend). Slice 3: a foreign
    asset id answers like a random one, search finds 0 foreign assets or nodes, foreign Permissions answer 404."""
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("workspace_isolation").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: workspaces are isolated"
    assert not [l for l in lines if "[FAIL]" in l]
    assert sum("[ OK ]" in l for l in lines) >= 140
    # the run routes are counted from the route table (23 today): the count is not part of what is checked here
    assert any("run routes x 6 Support runs answer like a missing run" in l for l in lines)
    for needed in ("revoking a Finance token answers like a missing token",
                   "/api/w/{Support}/summary answers like a missing workspace",
                   "ns_default counts 2 run(s) of Shared A only", "ns_default counts 1 run(s) of Shared B only",
                   # slice 3: the explorer's asset detail, search and Permissions routes
                   "fin_member: its 2 assets open (asset detail 200)",
                   "fin_member: Support's asset ticket_refund answers like a random asset id",
                   "sup_admin: search 'payroll_lookup' finds 0 Finance assets and 0 Finance nodes",
                   "sup_member: search 'Payroll' finds 0 Finance assets and 0 Finance nodes",
                   "fin_admin: Permissions of Support's ns node answer like a missing node"):
        assert any(needed in l for l in lines), needed
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_ws_%'").fetchall()
    assert left == []


def test_workspace_isolation_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("workspace_isolation").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@requires_postgres
def test_tool_filtering_demo_passes_and_leaves_nothing_behind():
    """Slice 2: through two proxy replicas over a fake upstream, granted tools pass, withheld ones never reach the
    provider or the client, a forced withheld tool is 403, policy and grant withdrawals hold on the next request on
    both replicas, and every decision is recorded without arguments."""
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("tool_filtering").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: tools are governed"
    assert not [l for l in lines if "[FAIL]" in l]
    assert sum("[ OK ]" in l for l in lines) >= 110
    for needed in ("Support anthropic stream on B: the client gets the NOTICE and end_turn, not the call",
                   "Support responses stream on A: the client gets the NOTICE and a message item, not the call",
                   "Finance chat stream on A: the client gets the call unchanged",
                   "Support responses on B: upstream sees ['mcp__github__create_issue', 'get_weather']",
                   "Finance anthropic on A: the provider never sees the github server",
                   "Support responses on B: the provider gets the github server",
                   "chat on B: 403 tool_not_permitted, nothing forwarded",
                   "responses stream on A: 403 tool_not_permitted, nothing forwarded",
                   "Finance chat on B: next request has no refund_payment: upstream sees []",
                   "Finance responses on B: next request has no refund_payment: upstream sees []",
                   "grant revoke: both proxy replicas acknowledged (pending 0)",
                   "get_weather withheld 6x in Support", "equal the decision rows",
                   "0 tool arguments, descriptions or server URLs in any of"):
        assert any(needed in l for l in lines), needed
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_tools_%'").fetchall()
    assert left == []


def test_tool_filtering_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("tool_filtering").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@pytest.mark.slow
@pytest.mark.perf  # M9 is a timing gate: only runs with -m perf, like the other timing checks
def test_context_types_demo_passes(tmp_path):
    """R3 context types, Task 16: the measure (M1, M2, M5, M6, M9, M10 and the carried measures) passes, its report
    is written and matches the example's shape, and the run leaves the environment as it found it. Builds the
    `ct-off` core for M10 (a few minutes) unless CC_CT_OFF_PYTHON names one that is built."""
    import json
    import os
    before = dict(os.environ)
    lines: list = []
    path = tmp_path / "ct-report.json"
    assert _load("context_types").run(POSTGRES_DSN or "", out=lines.append, report_path=str(path),
                                      ct_off_dir=os.environ.get("CC_CT_OFF_PYTHON")) == 0, "\n".join(lines)
    assert lines[-1].startswith("PASS: context types measured")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert [g["id"] for g in report["gates"]] == ["M1", "M2", "M5", "M6", "M9", "M10", "C1", "C2"]
    assert report["pass"] is True and report["failed"] == []
    assert dict(os.environ) == before


def test_context_types_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("context_types").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


def test_the_context_types_report_example_has_the_reports_shape():
    from ct import report
    rep = report.build({})  # nothing measured: every gate fails closed, the shape is the same
    assert report.check_schema(rep) == []
    assert rep["pass"] is False and rep["failed"][:6] == ["M1", "M2", "M5", "M6", "M9", "M10"]


@pytest.mark.slow
@pytest.mark.skipif(os.environ.get("CC_SKIP_PERF_GATES") == "1",
                    reason="timing gates are calibrated for the CI runner; CC_SKIP_PERF_GATES=1 skips them on a slower machine")
def test_responses_api_demo_passes(tmp_path):
    """R4 Responses API, Task 14: the measure (RM1, RM2, RM3, RM4, RM5, RM8, RM9, RM10) passes, its report is written
    and matches the example's shape, and the run leaves the environment as it found it. Builds the `ra-off` core for
    RM10 (a few minutes) unless CC_RA_OFF_PYTHON names one that is built; RM5 needs CC_TEST_POSTGRES_DSN."""
    import json
    import os
    before = dict(os.environ)
    lines: list = []
    path = tmp_path / "ra-report.json"
    assert _load("responses_api").run(POSTGRES_DSN or "", out=lines.append, report_path=str(path),
                                      ra_off_dir=os.environ.get("CC_RA_OFF_PYTHON")) == 0, "\n".join(lines)
    assert lines[-1].startswith("PASS: Responses API measured")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert [g["id"] for g in report["gates"]] == ["RM1", "RM2", "RM3", "RM4", "RM5", "RM8", "RM9", "RM10"]
    assert report["pass"] is True and report["failed"] == []
    assert dict(os.environ) == before


def test_responses_api_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("responses_api").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


def test_the_responses_api_report_example_has_the_reports_shape():
    from ra import report
    rep = report.build({})  # nothing measured: every gate fails closed, the shape is the same
    assert report.check_schema(rep) == []
    assert rep["pass"] is False and rep["failed"] == ["RM1", "RM2", "RM3", "RM4", "RM5", "RM8", "RM9", "RM10"]


def test_department_isolation_demo_explains_what_it_needs_without_a_server(capsys, monkeypatch):
    monkeypatch.delenv("CC_TEST_POSTGRES_DSN", raising=False)
    assert _load("department_isolation").main([]) == 2
    assert "CC_TEST_POSTGRES_DSN" in capsys.readouterr().out


def test_demo_restores_the_environment_and_temp_dir_when_the_server_is_unreachable():
    import os
    import tempfile
    tmp = Path(tempfile.gettempdir())
    before_env, before_dirs = dict(os.environ), set(tmp.glob("cc-c3-demo-*"))
    lines: list = []
    assert _load("department_isolation").run("postgresql://postgres:x@127.0.0.1:9/postgres?connect_timeout=2",
                                             out=lines.append) != 0
    assert any("cannot create the scratch database" in l for l in lines)
    assert dict(os.environ) == before_env
    assert set(tmp.glob("cc-c3-demo-*")) == before_dirs


def test_demo_refuses_the_live_database_name():
    lines: list = []
    assert _load("department_isolation").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0]


def test_attachment_reuse_demo_passes_or_says_the_attachments_work_is_missing():
    from context_compiler import _core
    import os
    before = dict(os.environ)
    lines: list = []
    code = _load("attachment_reuse").run(out=lines.append)
    assert dict(os.environ) == before
    if not hasattr(_core, "AttachmentObserver"):
        assert code == 3 and "feat/attachments" in lines[-1]
        pytest.skip("needs feat/attachments stages 0-2 (AttachmentObserver) merged")
    assert code == 0, "\n".join(lines)
    assert lines[-1] == "PASS: one upload, twenty inclusions, nineteen repeats"


def test_the_demo_png_is_a_valid_image_of_the_asked_size():
    data = _load("attachment_reuse").png(1000, 1000)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(data[16:20], "big") == 1000 and int.from_bytes(data[20:24], "big") == 1000


@requires_postgres
def test_shared_trial_seeds_two_isolated_departments(monkeypatch, tmp_path):
    import uuid
    from _dash import auth, remote_client
    trial = _load("shared_trial")
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))
    monkeypatch.setenv("CC_DASHBOARD_SECRET_PATH", str(tmp_path / "secret.key"))
    name = f"cc_trial_test_{uuid.uuid4().hex[:10]}"
    assert name != trial.TRIAL_DB
    app = None
    try:
        dsn = trial.create_db(POSTGRES_DSN, name)
        app, world, passwords = trial.setup_world(dsn)
        client = remote_client(app)

        def get(user, path):
            token = client.post("/api/auth/login", json={"username": user, "password": passwords[user]}).json()["token"]
            return client.get(path, headers=auth(token))

        def runs(user):
            r = get(user, "/api/runs")
            assert r.status_code == 200, r.text
            return {x["run_id"] for x in r.json()["runs"]}
        assert len(passwords) == 4 and all(len(p) == 16 for p in passwords.values())
        assert len(set(passwords.values())) == 4
        assert runs("finance") == set(world["fin"]["runs"])
        assert runs("support") == set(world["sup"]["runs"])
        assert len(world["fin"]["runs"]) >= 3 and len(world["sup"]["runs"]) >= 3 and len(world["unassigned"]) == 2
        assert get("finance", f"/api/runs/{world['sup']['runs'][0]}").status_code == 404
        tree = get("auditor", f"/api/catalog/nodes/{world['fin']['namespace_id']}")
        assert tree.status_code == 200
        assert tree.json()["node"]["name"] == "Reports" and tree.json().get("summary") is None
        assert runs("auditor") == set()
        assert runs("admin") >= set(world["fin"]["runs"] + world["sup"]["runs"] + world["unassigned"])
    finally:
        trial.close_dashboard(app)
        trial.drop_db(POSTGRES_DSN, name)


def test_shared_trial_refuses_the_live_database_and_the_reserved_ports():
    trial = _load("shared_trial")
    lines: list = []
    assert trial.run("postgresql://postgres:x@127.0.0.1:9/ccdb", 8752, out=lines.append) == 2 and "ccdb" in lines[0]
    for port in (8741, 8751, 8760):
        assert trial.run("postgresql://postgres:x@127.0.0.1:9/postgres", port, out=lines.append) == 2


@requires_postgres
def test_shared_trial_keep_reuses_the_seeded_world_on_a_second_start(monkeypatch):
    import uuid
    from _dash import auth, remote_client
    trial = _load("shared_trial")
    name = f"cc_trial_keep_{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(trial, "TRIAL_DB", name)

    def start():
        seen, lines = {}, []

        def serve(app, _port):
            client = remote_client(app)

            def login(user):
                pw = next(l.split()[1] for l in lines if l.startswith(f"  {user} "))
                return client.post("/api/auth/login", json={"username": user, "password": pw})
            r = client.get("/api/runs", headers=auth(login("finance").json()["token"]))
            seen["status"], seen["runs"] = r.status_code, {x["run_id"] for x in r.json()["runs"]}
            seen["admin"] = login("admin").status_code
        assert trial.run(POSTGRES_DSN, 8752, keep=True, out=lines.append, serve=serve) == 0, "\n".join(lines)
        return seen
    try:
        first, second = start(), start()
        assert first["status"] == second["status"] == 200 and first["admin"] == second["admin"] == 200
        assert len(first["runs"]) == 4 and first["runs"] == second["runs"]
    finally:
        trial.drop_db(POSTGRES_DSN, name)


def test_the_ccdb_guard_also_reads_pgdatabase_when_the_dsn_names_no_database(monkeypatch):
    guard = _load("shared_trial").refuses_ccdb
    monkeypatch.setenv("PGDATABASE", "ccdb")
    assert guard("host=127.0.0.1 user=postgres") and guard("postgresql://u@h/ccdb")
    assert not guard("postgresql://u@h/postgres")
    monkeypatch.delenv("PGDATABASE")
    assert not guard("host=127.0.0.1 user=postgres")


def test_shared_trial_explains_how_to_start_the_server_when_unreachable():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("shared_trial").run("postgresql://postgres:x@127.0.0.1:9/postgres", 8752, out=lines.append) == 2
    assert any("docker run" in l and "cc-c3-pg" in l for l in lines)
    assert dict(os.environ) == before


@requires_postgres
def test_pilot_demo_passes_and_leaves_nothing_behind():
    """Slice 4 (spec 11): three teams through two proxy replicas over a fixed-usage fake upstream; governed tools;
    Support's budget warns once per replica, then both replicas refuse within 2 s of $0.50 with the overshoot in the
    6.5 bound, and forward again within 2 s of the raise; the cost page's spend, cache and compression savings equal
    their sources; the ledger reconciles within 1%; the prompt is held only as the redacted run title and preview (at
    most 200 characters) and the tool arguments nowhere. It leaves no pool or thread of its own running."""
    import gc
    import os
    import threading
    import psycopg
    from psycopg_pool import ConnectionPool

    def open_pools():
        gc.collect()
        return {id(o) for o in gc.get_objects() if isinstance(o, ConnectionPool) and not o.closed}
    pools, threads = open_pools(), set(threading.enumerate())
    before = dict(os.environ)
    lines: list = []
    assert _load("pilot").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert open_pools() <= pools
    left_threads = {t.name for t in set(threading.enumerate()) - threads}
    assert not left_threads & {"cc-budget-sync", "cc-rule-actions", "cc-rule-notify-0", "cc-rule-notify-1"}, left_threads
    assert lines[-1] == "PASS: R2 pilot ready"
    assert not [l for l in lines if "[FAIL]" in l]
    assert sum("[ OK ]" in l for l in lines) >= 40
    for needed in ("both replicas synced their budget books (2 budgets each)",
                   "sup_member2: Runs list has", "0 foreign",
                   "Support on B: the upstream gets the tools without refund_payment",
                   "Finance on A: the upstream gets the tools unchanged ['refund_payment', 'get_weather']",
                   "Support forces refund_payment on A: 403 tool_not_permitted, nothing forwarded",
                   "one budget_warning event per replica (2 events)",
                   "both replicas refuse within 2 s of the total reaching $0.50",
                   "x-should-retry: false, nothing forwarded", "within the 6.5 bound",
                   "0 refusals", "both replicas forward Support again within 2 s",
                   "tool decisions: Support refund_payment withheld 2, refused 2", "no refusal before the total",
                   "once a replica refused Support it forwarded none", "blocked requests = the refusals the demo saw",
                   "the three compression figures differ", "one warning and one block per replica",
                   "the prompt text is held only as the run title and preview", "is redacted and at most 200",
                   "Research: AQ compression savings", "Support: provider cache savings",
                   "Finance: ledger", "workspaces + unattributed = org total",
                   "0 hits of the prompt's email address", "0 hits of the prompt past 200 characters",
                   "0 hits of the tool arguments", "Pilot summary (this period):"):
        assert any(needed in l for l in lines), needed
    table = lines[lines.index("Pilot summary (this period):") + 1:-1]
    assert table[0].split()[:3] == ["workspace", "members", "requests"]
    assert [r.split()[0] for r in table[1:4]] == ["Finance", "Support", "Research"]
    assert [r.split()[-2] for r in table[1:4]] == ["0", "2", "0"]  # withheld tools: Support's refund_payment on A and B
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_pilot_%'").fetchall()
    assert left == []


def test_pilot_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("pilot").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@requires_postgres
def test_mcp_permissions_demo_passes_and_leaves_nothing_behind():
    """R3 demo 3: an agent's MCP tools through two proxy replicas over a fake remote MCP server: pending until the
    digest is approved, only the granted tool listed and callable, ungranted calls refused no_grant and never sent,
    resources empty, the upstream secret (never the AQ token) upstream, a changed description quarantines both
    replicas until re-approved, a revoked grant empties the list, and the refusal rows equal the refusals sent."""
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("mcp_permissions").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: MCP tools are governed"
    assert not [l for l in lines if "[FAIL]" in l]
    for needed in ("tools/list is refused server_pending", "create_ticket is refused no_grant",
                   "delete_repo is refused no_grant", "resources/list is empty",
                   "the fake saw the secret on all", "and no AQ token",
                   "replica B: tools/list is refused server_quarantined", "the review shows changed: [delete_repo]",
                   "replica B: search_docs is served again", "tools/list on B is empty",
                   "refusal rows = the 4 refusals sent", "0 tool arguments, upstream secrets or tokens"):
        assert any(needed in l for l in lines), needed
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_mcp_%'").fetchall()
    assert left == []


def test_mcp_permissions_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("mcp_permissions").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@requires_postgres
def test_a2a_handoff_demo_passes_and_leaves_nothing_behind():
    """R4 demo 2: governed A2A handoffs through two proxy replicas over fake A2A agents: pending until approved, an
    ungranted caller refused, a sealed package reaching the granted agent redacted (the number in 0 payloads, tables
    and log lines), the same package a replay on the other replica, the same package to an agent without the Ledger
    handoff_blocked with 0 requests, delegation tickets carrying the chain (depth_exceeded on the fourth agent, no_grant
    for an origin that does not read the target), the task tree under the caller's run, the Guard stopping the task's
    LLM spend, and a changed card quarantining both replicas until re-approved. The honesty gate runs the direct path
    and must see the number."""
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("a2a_handoff").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: A2A handoffs are governed"
    assert not [l for l in lines if "[FAIL]" in l]
    for needed in ("the fake support_agent holds the account number in clear",
                   "the fake ops_agent (no grant anywhere) received the call",
                   "the Finance user is refused agent_pending", "an ungranted caller (the intern) is refused no_grant",
                   "the fake support_agent received it redacted", "the support task is a child of the planner's task",
                   "the same package again, on replica B, is a replay: handoff_blocked",
                   "a fresh package to ops_agent (not granted the Ledger) is handoff_blocked",
                   "ops_agent received 0 requests", "audit_agent received 0 requests",
                   "is a fourth agent: depth_exceeded", "for the analyst: no_grant",
                   "a ticket with another agent's credential is refused",
                   "a later one is refused by the Guard", "replica B observes the change and refuses agent_quarantined",
                   "replica A refuses agent_quarantined too", "support_agent is served again on B",
                   "refusal rows = the 8 refusals sent", "the account number is in 0 fake-agent payloads",
                   "the account number is in 0 rows of any of", "0 tokens, tickets or upstream secrets in any table",
                   "tokens, tickets and secrets are in 0 of"):
        assert any(needed in l for l in lines), needed
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_a2a_%'").fetchall()
    assert left == []


def test_a2a_handoff_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("a2a_handoff").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@requires_postgres
def test_gateway_integration_demo_passes_and_leaves_nothing_behind():
    """R3 demo 6: LiteLLM (outbound, managed keys) and Portkey (inbound, user_token) over fakes, two workspaces
    sending the same decisions through three paths: the gateway saw its headers and none of AQ's secrets, withheld
    tools never reach the provider, the decision JSON is byte-identical on every path, forged assertions and bare
    user headers are refused, reconciliation is ok within 1% for both gateways and drift with price_mismatch when
    LiteLLM's prices move, and a relay is charged once."""
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("gateway_integration").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: gateway integration"
    assert not [l for l in lines if "[FAIL]" in l]
    for needed in ("LiteLLM saw each workspace's own virtual key", "LiteLLM saw no AQ token",
                   "refused by the managed gateway (gateway_identity_required)",
                   "the provider saw AQ's key and no AQ token", "is byte-identical on the three paths (10/10)",
                   "a forged assertion is refused invalid_assertion", "a bare user header (no assertion) is refused",
                   "litellm-prod: verdict ok", "portkey-edge: verdict ok", "verdict drift, one price_mismatch",
                   "not twice", "hop marker verified, not charged", "0 tokens, gateway keys or secrets"):
        assert any(needed in l for l in lines), needed
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_gw_%'").fetchall()
    assert left == []


def test_gateway_integration_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("gateway_integration").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@requires_postgres
def test_embedded_sdk_demo_passes_and_leaves_nothing_behind():
    """R3 demo 7: an application runs the embedded runtime in its own process. Placement is off by default (the SDK
    refuses embedded_not_permitted) until the org admin enables it; support-app acting as two people sends the corpus
    through real Anthropic and OpenAI clients and every decision summary equals the proxy's, withheld tools and a
    budget block never reach the provider, Finance's markers are not in Support's bundle, the Node runtime does the
    same from a child process, the cost page shows the embedded spend once, calls pass while the control plane is
    stopped until the bundle expires, a revoked token is refused within 15 s, and nothing an application uploads
    holds a prompt, a token or a key."""
    pytest.importorskip("anthropic", reason="the embedded SDK demo drives real Anthropic clients (pip install anthropic)")
    pytest.importorskip("openai", reason="the embedded SDK demo drives real OpenAI clients (pip install openai)")
    import os
    import psycopg
    before = dict(os.environ)
    lines: list = []
    assert _load("embedded_sdk").run(POSTGRES_DSN, out=lines.append) == 0, "\n".join(lines)
    assert lines[-1] == "PASS: embedded SDK"
    assert not [l for l in lines if "[FAIL]" in l]
    # the Node half adds one served call (and its charge); it is skipped without sdk/nodejs/node_modules (a worktree)
    node_ran = not any("[skip] node or sdk/nodejs/node_modules is missing" in l for l in lines)
    for needed in ("the SDK refuses the call embedded_not_permitted", "the org admin enabled embedded for Support",
                   "is audited (runtime.set", "equals the proxy's, byte for byte (10/10)",
                   "the withheld ones did not", "Support's bundle holds 0 of Finance's markers",
                   "the call is refused", f"the application's {9 if node_ran else 8} charges",
                   "the budget ledger holds every served call once",
                   "the call still passes", "bundle 35 s old: the call is refused",
                   "the revoked token is refused", "the hosts list names", "hold 0 prompt texts, tokens or keys",
                   "0 tokens or provider keys in any of"):
        assert any(needed in l for l in lines), needed
    assert any("The Node runtime" in l for l in lines)
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        left = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_demo_sdk_%'").fetchall()
    assert left == []


def test_embedded_sdk_demo_refuses_ccdb():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("embedded_sdk").run("postgresql://postgres:x@127.0.0.1:9/ccdb", out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    assert dict(os.environ) == before


@pytest.mark.slow
def test_framework_middleware_demo_passes():
    """R5 demo: the same research task through each agent framework installed here (LangGraph, OpenAI Agents, Strands,
    the Claude Agent SDK with its real CLI, and in a Node child process the AI SDK and LangChain.js). Per measured
    framework: both model calls governed with 0 ungoverned provider requests, search_docs executed and delete_repo
    refused, resume-after-revoke refused with nothing executed, 3 invocations -> 3 runs under the person, and 0 markers
    uploaded. A framework missing from the environment is skipped with a note; at least one must be measured."""
    import os
    before = dict(os.environ)
    lines: list = []
    code = _load("framework_middleware").run(out=lines.append)
    failures = [l for l in lines if "[FAIL]" in l]
    if (os.environ.get("CC_FW_REQUIRE_ALL") != "1" and len(failures) == 1 and "frameworks measured, " in failures[0]
            and failures[0].lstrip().startswith("[FAIL] 0 frameworks measured")):
        # The Python CI job installs none of the framework packages (the job that does is ci-frameworks.patch, which
        # needs the workflow scope), so nothing can be measured there; test_fw_corpus's CC_FW_REQUIRE_ALL guard is
        # what makes a missing framework an error where the pins are installed.
        pytest.skip("no agent framework is installed in this environment")
    assert code == 0, "\n".join(lines)
    assert lines[-1] == "PASS: framework middleware"
    assert not [l for l in lines if "[FAIL]" in l]
    text = "\n".join(lines)
    measured = text.count("model calls governed: 2 (provider requests no begin admitted: 0)")
    skipped = text.count("skipped:")
    assert measured >= 1 and measured + skipped == 6, text
    for needed in ("tools refused:", "resume after revoke: refused, 0 executed", "one run per invocation: 3 invocations -> 3 runs",
                   "markers uploaded: 0"):
        assert text.count(needed) == measured, needed


@requires_postgres
@pytest.mark.skipif(os.environ.get("CC_SKIP_PERF_GATES") == "1",
                    reason="timing gates are calibrated for the CI runner; CC_SKIP_PERF_GATES=1 skips them on a slower machine")
def test_scaling_demo_passes(tmp_path):
    """C3 R3 Task 13: k = 3 replicas behind a round-robin balancer give the k = 1 answers on the decision corpus and
    hold every scaling gate (G1-G9); with the shared state off G1, G6 and G8b fail (G10). The report is written to
    tmp_path, never into the checkout; the environment is restored and no scratch database is left."""
    import json
    import os
    import psycopg
    before = dict(os.environ)
    import subprocess
    import sys
    # A subprocess with a hard wall-clock limit: the demo has its own deadline (CC_SCALE_DEADLINE_S; it kills its
    # replicas and fails), and past the limit this test kills the whole process tree, so a starved machine fails in
    # bounded time instead of hanging the suite (two runs hung > 40 min on Windows).
    limit = float(os.environ.get("CC_SCALE_TEST_TIMEOUT_S", "2700"))
    env = {k: v for k, v in os.environ.items() if k != "CC_METRICS_DSN"}
    env.update(CC_TEST_POSTGRES_DSN=POSTGRES_DSN, CC_SCALE_DEADLINE_S=str(max(60.0, limit - 300)))
    log = tmp_path / "scaling.log"
    with open(log, "wb") as fh:
        proc = subprocess.Popen([sys.executable, "-u", str(DEMO / "scaling.py"), "--k", "3", "--out", str(tmp_path)],
                                stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        try:
            proc.wait(limit)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=60)
            proc.kill()
            proc.wait(30)
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    assert not timed_out, f"scaling demo exceeded {limit:.0f} s and was killed; last output:\n" + "\n".join(lines[-40:])
    code = proc.returncode
    assert code == 0, "\n".join(lines[-80:])
    assert "PASS: the scaling gates hold" in lines
    report = json.loads((tmp_path / "scale-report.json").read_text(encoding="utf-8"))
    gates = {g["gate"]: g for g in report["gates"]}
    assert set(gates) >= {"G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8a", "G8b", "G8c", "G8d", "G8e", "G9", "G10"}
    assert all(g["passed"] for g in gates.values()) and report["passed"] is True
    assert all(v["failed_without_shared_state"] for v in report["honesty"].values())
    assert dict(os.environ) == before
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        assert c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'cc_scale_%'").fetchall() == []


def test_scaling_demo_refuses_ccdb_and_a_single_replica():
    import os
    before = dict(os.environ)
    lines: list = []
    assert _load("scaling").run("postgresql://postgres:x@127.0.0.1:9/ccdb", 3, out=lines.append) == 2
    assert "ccdb" in lines[0] and len(lines) == 1
    lines.clear()
    assert _load("scaling").run("postgresql://postgres:x@127.0.0.1:9/postgres", 1, out=lines.append) == 2
    assert "--k" in lines[0]
    assert dict(os.environ) == before
