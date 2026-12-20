"""Split a workspace by client on a scratch Postgres (never ccdb): dry run writes nothing, apply moves exactly the planned rows,
totals hold, undo restores the row sets, a second apply is a no-op, a pseudonymous source is refused, sample rows are untouched,
the CLI writes its manifest before the commit, the admin API and the shared-mode tenant role work. Rules are Rust's
(`cc_policy::split_workspaces`); these tests drive the thin Python around it."""
from __future__ import annotations

import argparse
import json
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("psycopg")

import psycopg  # noqa: E402

from context_compiler import catalog_store as store, workspace_split as ws  # noqa: E402

NS = uuid.UUID("11111111-2222-3333-4444-555555555555")
#: every table whose rows the split may touch, plus what it creates; compared whole before / after / after undo.
WATCHED = ("cc_runs", "cc_llm_usage", "cc_guard_events", "cc_run_workspaces", "cc_run_namespaces", "cc_run_agents", "cc_guard_event_workspaces",
           "cc_tool_access_decisions", "cc_embedded_content", "cc_context_manifest", "cc_response_chain", "cc_agents", "cc_workspaces",
           "cc_client_profile_workspaces", "cc_run_applications", "cc_sample_rows", "cc_catalogs", "cc_namespaces")


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)


def rid(key: str) -> str:
    return str(uuid.uuid5(NS, key))


def prepare(dsn):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, [])  # the one-time step that makes ws_default
        c.commit()


def seed(dsn):
    """claude_code x4 (one with a child run and agents), codex x3, embedded x2 (client langgraph), cursor x1 (stays), a sample run, and a run of
    another workspace. Every run has usage, guard events and the run-keyed workspace rows."""
    from context_compiler import local_attribution as la
    with psycopg.connect(dsn) as c:
        from context_compiler import sample_org
        sample_org.ensure_schema(c)
        la.ensure_schema(c)
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name, created_by) VALUES ('ws_other', 'org_default', 'Other', 't')")
        c.execute("INSERT INTO cc_agents (workspace_id, name, owner, model, owner_principal_id) VALUES ('ws_default', 'planner', 'me', 'claude', 'usr_owner')")
        specs = ([(f"cc{i}", "claude_code", "proxy", "ws_default") for i in range(4)] + [(f"cx{i}", "codex", "proxy", "ws_default") for i in range(3)]
                 + [(f"em{i}", "langgraph", "embedded", "ws_default") for i in range(2)] + [("cu0", "cursor", "proxy", "ws_default"),
                    ("sm0", "sample", "proxy", "ws_default"), ("ot0", "claude_code", "proxy", "ws_other")])
        for key, client, path, w in specs:
            r = rid(key)
            c.execute("INSERT INTO cc_runs (run_id, client, path, title, cost_usd) VALUES (%s, %s, %s, %s, 1.5)", (r, client, path, key))
            c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, unattributed) VALUES (%s, %s, 'u', FALSE)", (r, w))
            c.execute("INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by) VALUES (%s, %s, 'attribution:default')",
                      (r, "ns_default"))
            c.execute("INSERT INTO cc_llm_usage (run_id, model, input_tokens, output_tokens) VALUES (%s, 'm', 10, 5)", (r,))
            req = rid("req-" + key)
            c.execute("INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, message) VALUES (%s, %s, %s, 'k', 'warn', 'm')",
                      (r, r, req))
            c.execute("INSERT INTO cc_guard_event_workspaces (request_id, workspace_id) VALUES (%s, %s)", (req, w))
            c.execute("INSERT INTO cc_tool_access_decisions (request_id, run_id, workspace_id, phase, tool, outcome, reason, policy_version) "
                      "VALUES (%s, %s, %s, 'request', 't', 'refused', 'x', 1)", (rid("tad-" + key), r, w))
            c.execute("INSERT INTO cc_response_chain (workspace_id, response_hash, conv_key, run_id) VALUES (%s, %s, %s, %s)",
                      (w, bytes.fromhex(rid("rc" + key).replace("-", "")), bytes(16), r))
            c.execute("INSERT INTO cc_embedded_content (workspace_id, request_id, run_id, seq, packet_id, role) VALUES (%s, %s, %s, 0, %s, 'user')",
                      (w, rid("ec-" + key), r, rid("pk-" + key)))
            c.execute("INSERT INTO cc_context_manifest (request_id, workspace_id, run_id) VALUES (%s, %s, %s)", (rid("cm-" + key), w, r))
            if client == "langgraph":
                c.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id) VALUES (%s, 'planner', %s, 'app')", (r, w))
        # a subagent child of cc0: no row of its own, follows its root
        child = rid("cc0-child")
        c.execute("INSERT INTO cc_runs (run_id, parent_run_id, client, path, title) VALUES (%s, %s, 'claude_code', 'proxy', 'child')", (child, rid("cc0")))
        c.execute("INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, message) VALUES (%s, %s, %s, 'k', 'warn', 'm')",
                  (child, rid("cc0"), rid("req-child")))
        c.execute("INSERT INTO cc_guard_event_workspaces (request_id, workspace_id) VALUES (%s, 'ws_default')", (rid("req-child"),))
        c.execute("INSERT INTO cc_sample_rows (kind, ref_id) VALUES ('run', %s)", (rid("sm0"),))
        c.commit()


def snap(dsn, tables=WATCHED) -> dict:
    out = {}
    with psycopg.connect(dsn) as c:
        for t in tables:
            if c.execute("SELECT to_regclass(%s) IS NOT NULL", (t,)).fetchone()[0]:
                out[t] = c.execute(f"SELECT COUNT(*), md5(COALESCE(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()  # noqa: S608
        c.rollback()
    return out


def q(dsn, sql, args=()):
    with psycopg.connect(dsn) as c:
        r = c.execute(sql, args).fetchall()
        c.rollback()
    return r


@pytest.fixture
def dsn():
    with scratch_dsn("cc_split") as d:
        prepare(d)
        seed(d)
        yield d


def test_dry_run_writes_nothing_and_counts_per_client(dsn):
    before = snap(dsn, WATCHED + ("cc_audit_log", "cc_catalog_meta"))
    with psycopg.connect(dsn) as c:
        p = ws.plan(c)
        c.rollback()
    assert snap(dsn, WATCHED + ("cc_audit_log", "cc_catalog_meta")) == before
    assert p["ok"] and [x["name"] for x in p["create"]] == ["Claude Code", "Codex", "Embedded agents"]
    by = {m["key"]: m for m in p["moves"]}
    assert by["claude_code"]["runs"] == 4 and by["codex"]["runs"] == 3 and by["embedded"]["runs"] == 2
    # the child has no row, so the guard events of cc0 and its child both count (family)
    assert by["claude_code"]["tables"]["cc_run_workspaces"] == 4
    assert by["claude_code"]["tables"]["cc_guard_event_workspaces"] == 5
    assert by["embedded"]["tables"]["cc_run_agents"] == 2
    assert p["totals"]["runs"] == 9
    assert [x["client"] for x in p["left_in_source"]] == ["cursor"]
    assert "cc_run_applications" in " ".join(x["table"] for x in p["left_in_place"])


def test_apply_moves_exactly_the_planned_rows_and_undo_restores_them(dsn, tmp_path):
    before = snap(dsn)
    totals = {t: q(dsn, f"SELECT COUNT(*) FROM {t}")[0][0] for t in ("cc_runs", "cc_llm_usage", "cc_guard_events", "cc_run_workspaces")}  # noqa: S608
    man = tmp_path / "m.json"
    with psycopg.connect(dsn) as c:
        res = ws.apply(c, ws.SOURCE, "tester", "local")
        ws._write_manifest(str(man), res["manifest"])
        c.commit()
    assert res["action"] == "applied"
    by_name = {w[1]: w[0] for w in q(dsn, "SELECT workspace_id, name FROM cc_workspaces")}
    assert {"Claude Code", "Codex", "Embedded agents"} <= set(by_name)
    # the new workspaces sit in the source's department
    dept = q(dsn, "SELECT DISTINCT department_id FROM cc_workspace_departments WHERE workspace_id IN (%s, %s, %s, 'ws_default')",
             (by_name["Claude Code"], by_name["Codex"], by_name["Embedded agents"]))
    assert len(dept) == 1
    for name, n in (("Claude Code", 4), ("Codex", 3), ("Embedded agents", 2)):
        w = by_name[name]
        assert q(dsn, "SELECT COUNT(*) FROM cc_run_workspaces WHERE workspace_id = %s", (w,))[0][0] == n
        ns = q(dsn, "SELECT runs_schema_id FROM cc_workspaces WHERE workspace_id = %s", (w,))[0][0]
        assert q(dsn, "SELECT COUNT(*) FROM cc_run_namespaces WHERE namespace_id = %s", (ns,))[0][0] == n
    cw = by_name["Claude Code"]
    assert q(dsn, "SELECT COUNT(*) FROM cc_guard_event_workspaces WHERE workspace_id = %s", (cw,))[0][0] == 5  # 4 roots + the child's
    assert q(dsn, "SELECT COUNT(*) FROM cc_tool_access_decisions WHERE workspace_id = %s", (cw,))[0][0] == 4
    assert q(dsn, "SELECT COUNT(*) FROM cc_response_chain WHERE workspace_id = %s", (cw,))[0][0] == 4
    ew = by_name["Embedded agents"]
    assert q(dsn, "SELECT COUNT(*) FROM cc_run_agents WHERE workspace_id = %s", (ew,))[0][0] == 2
    assert q(dsn, "SELECT COUNT(*) FROM cc_embedded_content WHERE workspace_id = %s", (ew,))[0][0] == 2
    assert q(dsn, "SELECT COUNT(*) FROM cc_context_manifest WHERE workspace_id = %s", (ew,))[0][0] == 2
    assert q(dsn, "SELECT name FROM cc_agents WHERE workspace_id = %s", (ew,)) == [("planner",)]  # registry copy
    assert q(dsn, "SELECT owner_principal_id FROM cc_agents WHERE workspace_id = %s", (ew,)) == [("usr_owner",)]  # the accountable owner is copied
    # left alone: cursor, the sample run, the other workspace's run
    assert {r[0] for r in q(dsn, "SELECT run_id::text FROM cc_run_workspaces WHERE workspace_id = 'ws_default'")} == {rid("cu0"), rid("sm0")}
    assert q(dsn, "SELECT workspace_id FROM cc_run_workspaces WHERE run_id = %s", (rid("ot0"),)) == [("ws_other",)]
    assert q(dsn, "SELECT COUNT(*) FROM cc_run_namespaces WHERE namespace_id = 'ns_default'")[0][0] == 3  # cursor, sample, other
    # totals before == after
    after_totals = {t: q(dsn, f"SELECT COUNT(*) FROM {t}")[0][0] for t in totals}  # noqa: S608
    assert after_totals == totals
    # the run table and usage are untouched byte for byte (they follow the link)
    after = snap(dsn)
    for t in ("cc_runs", "cc_llm_usage", "cc_guard_events", "cc_sample_rows", "cc_run_applications"):
        assert after[t] == before[t], t
    # routing for new traffic: the existing client-profile mapping
    assert dict(q(dsn, "SELECT client_profile, workspace_id FROM cc_client_profile_workspaces")) == {"claude_code": cw, "codex": by_name["Codex"]}
    # the audit row
    assert q(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'workspaces.split_by_client'")[0][0] == 1
    # the manifest holds the ids
    m = json.loads(man.read_text())
    assert sum(len(e["runs"]) for e in m["moved"]) == 9 and len(m["created"]) == 3
    # second apply: a no-op, no audit row
    with psycopg.connect(dsn) as c:
        again = ws.apply(c, ws.SOURCE, "tester", "local")
        c.rollback()
    assert again["action"] == "noop"
    assert q(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'workspaces.split_by_client'")[0][0] == 1
    # undo restores the row sets exactly, removes the empty created workspaces and the mappings
    with psycopg.connect(dsn) as c:
        u = ws.undo(c, m, "tester")
        c.commit()
    assert sum(u["skipped"].values()) == 0 and len(u["workspaces_removed"]) == 3
    assert snap(dsn) == before
    with psycopg.connect(dsn) as c:  # undo twice: nothing more happens
        u2 = ws.undo(c, m, "tester")
        c.commit()
    assert sum(u2["restored"].values()) == 0
    assert snap(dsn) == before


def test_new_runs_after_the_split_are_moved_by_a_second_apply(dsn):
    with psycopg.connect(dsn) as c:
        ws.apply(c, ws.SOURCE, "tester", "local")
        c.commit()
    with psycopg.connect(dsn) as c:  # a straggler written to the source after the split (an old embedded credential)
        r = rid("late")
        c.execute("INSERT INTO cc_runs (run_id, client, path) VALUES (%s, 'x', 'embedded')", (r,))
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, 'ws_default')", (r,))
        c.commit()
    with psycopg.connect(dsn) as c:
        res = ws.apply(c, ws.SOURCE, "tester", "local")
        c.commit()
    assert res["action"] == "applied" and res["plan"]["create"] == [] and res["plan"]["totals"]["runs"] == 1
    assert q(dsn, "SELECT w.name FROM cc_run_workspaces r JOIN cc_workspaces w USING (workspace_id) WHERE r.run_id = %s", (rid("late"),)) == [("Embedded agents",)]


def test_a_pseudonymous_source_is_refused_and_nothing_changes(dsn):
    from context_compiler import privacy_stage, telemetry_rules
    privacy_stage._reset_for_tests()
    with psycopg.connect(dsn) as c:
        errs = telemetry_rules.save(c, "ws_default", {"version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]),
                                                      "mode": "aggregate_only"}, "t")
        assert errs == [], errs
        c.commit()
    privacy_stage._reset_for_tests()
    before = snap(dsn)
    with psycopg.connect(dsn) as c:
        with pytest.raises(ws.SplitError) as e:
            ws.apply(c, ws.SOURCE, "tester", "local")
        c.rollback()
        assert e.value.code == "privacy_mode"
        p = ws.plan(c)
    assert not p["ok"] and p["refused"]["code"] == "privacy_mode" and p["moves"] == []
    assert snap(dsn) == before
    privacy_stage._reset_for_tests()


def test_an_admin_mapping_is_never_overwritten(dsn):
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO cc_client_profile_workspaces (client_profile, workspace_id, updated_by) VALUES ('codex', 'ws_other', 'admin')")
        c.commit()
    with psycopg.connect(dsn) as c:
        res = ws.apply(c, ws.SOURCE, "tester", "local")
        c.commit()
    assert {r["client_profile"] for r in res["manifest"]["routes"]} == {"claude_code"}
    assert q(dsn, "SELECT workspace_id FROM cc_client_profile_workspaces WHERE client_profile = 'codex'") == [("ws_other",)]


def test_undo_leaves_rows_that_moved_on_and_keeps_a_workspace_that_has_runs(dsn):
    with psycopg.connect(dsn) as c:
        res = ws.apply(c, ws.SOURCE, "tester", "local")
        c.commit()
    moved = next(e for e in res["manifest"]["moved"] if e["key"] == "codex")
    with psycopg.connect(dsn) as c:  # an admin moved one codex run elsewhere afterwards
        c.execute("UPDATE cc_run_workspaces SET workspace_id = 'ws_other' WHERE run_id = %s", (moved["runs"][0],))
        c.commit()
    with psycopg.connect(dsn) as c:
        u = ws.undo(c, res["manifest"], "tester")
        c.commit()
    assert u["skipped"]["cc_run_workspaces"] == 1
    assert q(dsn, "SELECT workspace_id FROM cc_run_workspaces WHERE run_id = %s", (moved["runs"][0],)) == [("ws_other",)]
    assert moved["target"] in u["workspaces_kept"] or q(dsn, "SELECT COUNT(*) FROM cc_workspaces WHERE workspace_id = %s", (moved["target"],))[0][0] == 0


def test_a_bad_manifest_is_refused(dsn):
    with psycopg.connect(dsn) as c:
        with pytest.raises(ws.SplitError):
            ws.undo(c, {"kind": "other"}, "t")
        c.rollback()


def _args(dsn, **kw):
    base = dict(dsn=dsn, source="ws_default", dry_run=False, apply=False, undo=None, manifest=None, json=False, no_move=False, no_wait=False)
    return argparse.Namespace(**{**base, **kw})


def test_cli_dry_run_apply_undo_and_manifest_before_commit(dsn, tmp_path):
    before = snap(dsn)
    lines: list = []
    assert ws.run(_args(dsn, dry_run=True), lines.append) == 0
    assert snap(dsn) == before and any("move 4 run(s) to Claude Code" in x for x in lines) and "dry run: nothing was written" in lines
    assert ws.run(_args(dsn, apply=True), lines.append) == 2  # no manifest path
    # the manifest cannot be written (a directory is there): nothing is committed
    bad = tmp_path / "dir"
    bad.mkdir()
    assert ws.run(_args(dsn, apply=True, manifest=str(bad)), lines.append) == 1
    assert snap(dsn) == before
    man = tmp_path / "out" / "m.json"
    assert ws.run(_args(dsn, apply=True, manifest=str(man)), lines.append) == 0
    assert man.exists() and snap(dsn) != before
    assert ws.run(_args(dsn, apply=True, manifest=str(tmp_path / "m2.json")), lines.append) == 0
    assert not (tmp_path / "m2.json").exists()  # the second apply wrote no manifest
    assert ws.run(_args(dsn, undo=str(man)), lines.append) == 0
    assert snap(dsn) == before


def test_the_real_command_line_dry_run_apply_undo(dsn, tmp_path, capsys):
    from context_compiler import cli
    before = snap(dsn)
    assert cli.main(["workspaces", "split-by-client", "--dry-run", "--dsn", dsn]) == 0
    assert "move 4 run(s) to Claude Code" in capsys.readouterr().out and snap(dsn) == before
    man = str(tmp_path / "undo.json")
    assert cli.main(["workspaces", "split-by-client", "--apply", "--manifest", man, "--dsn", dsn]) == 0
    assert cli.main(["workspaces", "split-by-client", "--undo", man, "--dsn", dsn]) == 0
    assert snap(dsn) == before
    with pytest.raises(SystemExit):  # exactly one of the three
        cli.main(["workspaces", "split-by-client", "--dry-run", "--apply", "--dsn", dsn])


def _api_checks(client, h_admin, h_viewer, dsn):
    path = "/api/account/split-by-client"
    for method in ("get", "post"):  # administrators only
        assert getattr(client, method)(path, headers=h_viewer).status_code in (401, 403), method
    assert client.post(path + "/undo", headers=h_viewer, json={"manifest": {}}).status_code in (401, 403)
    before = snap(dsn)
    r = client.get(path, headers=h_admin)
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["ok"] and p["totals"]["runs"] == 9 and p["moves"][0]["name"] == "Claude Code"
    assert snap(dsn) == before  # the GET wrote nothing
    r = client.post(path, headers=h_admin, json={})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["action"] == "applied" and out["moved"]["codex"]["cc_run_workspaces"] == 3
    assert client.post(path, headers=h_admin, json={}).json()["action"] == "noop"
    assert q(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'workspaces_split_by_client'")[0][0] == 1
    bad = client.post(path + "/undo", headers=h_admin, json={"manifest": {"kind": "x"}})
    assert bad.status_code == 409 and bad.json()["error"] == "bad_manifest"
    u = client.post(path + "/undo", headers=h_admin, json={"manifest": out["manifest"]})
    assert u.status_code == 200, u.text
    assert sum(u.json()["restored"].values()) > 0 and len(u.json()["workspaces_removed"]) == 3
    return before


def test_admin_api_local_install(monkeypatch):
    import _local_ws_world as lw
    from context_compiler.dashboard.auth import Role
    with scratch_dsn("cc_split_api") as dsn:
        w = lw.make_world(monkeypatch, dsn)
        seed(dsn)
        viewer = lw.account(w.app, dsn, Role.VIEWER, member="viewer")
        before = snap(dsn)
        _api_checks(w.client, w.h(w.admin), w.h(viewer), dsn)
        assert snap(dsn)["cc_run_workspaces"] == before["cc_run_workspaces"]  # restored


def test_the_organization_tree_shows_the_three_workspaces_with_their_agents(monkeypatch):
    import _local_ws_world as lw
    with scratch_dsn("cc_split_tree") as dsn:
        w = lw.make_world(monkeypatch, dsn)
        seed(dsn)
        h = w.h(w.admin)
        assert w.client.post("/api/account/split-by-client", headers=h, json={}).status_code == 200
        body = w.client.get("/api/account/workspaces", headers=h).json()
        listed = {x["name"]: x for x in (body if isinstance(body, list) else body["workspaces"])}
        assert {"Default", "Claude Code", "Codex", "Embedded agents"} <= set(listed), list(listed)
        assert {listed[n]["department_name"] for n in ("Default", "Claude Code", "Codex", "Embedded agents")} == {"General"}
        # the members of Default are members of each new workspace (the person who ran the work still sees it)
        mem = dict(q(dsn, "SELECT workspace_id, COUNT(*) FROM cc_workspace_members GROUP BY 1"))
        assert mem[listed["Codex"]["id"]] == mem["ws_default"] > 0
        # the tree's per-workspace facts: the agent now belongs to Embedded agents, and nothing else changed for Default
        from context_compiler import org_tree_api
        with psycopg.connect(dsn) as c:
            agents = org_tree_api.node_data(c)["agents"]
            c.rollback()
        assert agents.get(listed["Embedded agents"]["id"]) == 1


def test_admin_api_shared_install_under_the_tenant_role(monkeypatch):
    """The shared-mode pool runs every request as `cc_tenant` (row-level security): the plan, the moves, the undo and the removal of the
    created workspaces must all work there, and a viewer is refused. Routing rows are never written in shared mode (a request names its
    workspace by its token)."""
    from context_compiler import workspace_store as wstore
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    from _dash import auth, make_user, remote_client
    import _local_ws_world as lw
    with scratch_dsn("cc_split_sh") as dsn:
        lw.prepare(dsn)
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        assert app.state.install_mode == "shared"
        seed(dsn)  # after start-up: it makes ws_default
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as c:
            wstore.mirror_users(c, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            c.commit()
            assert c.execute("SELECT rolname FROM pg_roles WHERE rolname = 'cc_tenant'").fetchone() is not None
        client = remote_client(app)
        _api_checks(client, auth(admin.token), auth(viewer.token), dsn)
        assert q(dsn, "SELECT COUNT(*) FROM cc_client_profile_workspaces")[0][0] == 0
