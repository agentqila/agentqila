"""`workspaces split-by-client --no-move` on a scratch Postgres (never ccdb): the mode for a pseudonymised source, whose history must stay.

The three workspaces are created with the SOURCE's privacy (the stored telemetry profile and the content-settings row), each with its own
derived pseudonym key; no run and no per-run row changes; the client routing follows once the proxy can have read the new profiles; the admin's
own mapping survives; a second apply is a no-op; undo removes only what was created. Rules are Rust's (`cc_policy::split_workspaces`)."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("psycopg")

import psycopg  # noqa: E402

from context_compiler import workspace_split as ws  # noqa: E402
# fixtures and helpers of the move-mode tests (same seed, same world)
from test_workspace_split_pg import (WATCHED, _args, _never_the_live_database, dsn, q, rid, seed, snap)  # noqa: E402,F401

PRIVACY_TABLES = ("cc_workspace_settings", "cc_privacy_settings")
NAMES = ("Claude Code", "Codex", "Embedded agents")
NM_WATCHED = WATCHED + PRIVACY_TABLES + ("cc_workspace_members", "cc_catalog_grants")
WIDE = NM_WATCHED + ("cc_audit_log", "cc_privacy_audit", "cc_catalog_meta")


@pytest.fixture(autouse=True)
def _fresh_privacy_cache():
    """privacy_stage keeps each workspace's profile for a few seconds in this process: never carry one test's into the next."""
    from context_compiler import privacy_stage
    privacy_stage._reset_for_tests()
    yield
    privacy_stage._reset_for_tests()


def diff(a: dict, b: dict) -> list:
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def make_pseudonymous(dsn, retention=45, epoch="weekly"):
    """ws_default in pseudonymised_controlled (stored profile, retention, epoch) with a content-mode row, like the owner's install."""
    from context_compiler import privacy_mode, privacy_stage, telemetry_rules
    privacy_stage._reset_for_tests()
    prof = telemetry_rules.preset("pseudonymised") or {}
    prof = {**prof, "version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]), "mode": "pseudonymised_controlled",
            "retention_days": retention, "storage_epoch": epoch}
    with psycopg.connect(dsn) as c:
        errs = telemetry_rules.save(c, "ws_default", prof, "t")
        assert errs == [], errs
        privacy_mode.ensure_schema(c)
        for pid, role in (("alice", "admin"), ("bob", "user")):  # people who must still see the runs of the new workspaces
            c.execute("INSERT INTO cc_principals (principal_id, kind, display_name) VALUES (%s, 'user', %s) ON CONFLICT DO NOTHING", (pid, pid))
            c.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by) VALUES ('ws_default', %s, %s, 't') "
                      "ON CONFLICT DO NOTHING", (pid, role))
        c.execute("INSERT INTO cc_privacy_settings (scope, mode, updated_by) VALUES ('ws_default', 'encrypted', 't') "
                  "ON CONFLICT (scope) DO UPDATE SET mode = 'encrypted'")
        c.commit()
    privacy_stage._reset_for_tests()
    return prof


def age_workspaces(dsn, seconds=120):
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE cc_workspaces SET created_at = NOW() - make_interval(secs => %s) WHERE name = ANY(%s)", (seconds, list(NAMES)))
        c.commit()


def no_move_apply(dsn, actor="tester", mode="local"):
    with psycopg.connect(dsn) as c:
        res = ws.apply(c, ws.SOURCE, actor, mode, False)
        if res["action"] == "applied":
            c.commit()
        else:
            c.rollback()
    return res


def test_dry_run_writes_nothing_and_says_what_it_would_do(dsn):
    make_pseudonymous(dsn)
    before = snap(dsn, WIDE)
    with psycopg.connect(dsn) as c:
        p = ws.plan(c, ws.SOURCE, False)
        lines: list = []
        ws.render(p, lines.append)
        c.rollback()
    assert snap(dsn, WIDE) == before
    assert p["ok"] and p["move_history"] is False and p["moves"] == []
    assert [x["name"] for x in p["create"]] == list(NAMES)
    assert p["history_stays"]["runs"] == 9
    inh = p["privacy_inherit"]
    assert inh["telemetry_mode"] == "pseudonymised_controlled" and inh["copy_telemetry_profile"] and inh["content_mode"] == "encrypted"
    assert all(r["action"] == "write_later" for r in p["routes"])
    text = "\n".join(lines)
    assert "history stays in Default: 9 run(s)" in text and "pseudonymised_controlled" in text and "pseudonym key: own" in text
    with psycopg.connect(dsn) as c:  # the ordinary mode still refuses this source
        assert ws.plan(c, ws.SOURCE)["refused"]["code"] == "privacy_mode"
        c.rollback()


def test_apply_inherits_privacy_moves_no_row_and_undo_removes_only_what_it_made(dsn):
    from context_compiler import _core, privacy_mode, privacy_stage
    prof = make_pseudonymous(dsn)
    with psycopg.connect(dsn) as c:  # an admin already routed codex elsewhere: it must survive
        c.execute("INSERT INTO cc_client_profile_workspaces (client_profile, workspace_id, updated_by) VALUES ('codex', 'ws_other', 'admin')")
        c.commit()
    before = snap(dsn, NM_WATCHED)
    runs_before = q(dsn, "SELECT run_id::text, workspace_id FROM cc_run_workspaces ORDER BY 1")
    ns_before = q(dsn, "SELECT run_id::text, namespace_id FROM cc_run_namespaces ORDER BY 1")
    res = no_move_apply(dsn)
    assert res["action"] == "applied" and res["manifest"]["moved"] == [] and len(res["manifest"]["created"]) == 3
    assert res["manifest"]["routes"] == []  # too early: the proxy has not read the new profiles yet
    assert res["wait_s"] > 0 and {r["client_profile"] for r in res["routes_pending"]} == {"claude_code"}
    by_name = {w[1]: w[0] for w in q(dsn, "SELECT workspace_id, name FROM cc_workspaces")}
    assert set(NAMES) <= set(by_name)
    # no run and no per-run row changed, in any table
    assert q(dsn, "SELECT run_id::text, workspace_id FROM cc_run_workspaces ORDER BY 1") == runs_before
    assert q(dsn, "SELECT run_id::text, namespace_id FROM cc_run_namespaces ORDER BY 1") == ns_before
    after = snap(dsn, NM_WATCHED)
    for t in ("cc_runs", "cc_llm_usage", "cc_guard_events", "cc_run_workspaces", "cc_run_namespaces", "cc_run_agents", "cc_guard_event_workspaces",
              "cc_tool_access_decisions", "cc_embedded_content", "cc_context_manifest", "cc_response_chain", "cc_agents", "cc_sample_rows"):
        assert after[t] == before[t], t
    # the new workspaces carry the source's privacy: profile (mode, retention, epoch), content mode, department, members
    privacy_stage._reset_for_tests()
    with psycopg.connect(dsn) as c:
        src = privacy_stage.of(c, "ws_default")
        floor, overrides = privacy_mode.read_settings(c)
        for n in NAMES:
            w = privacy_stage.of(c, by_name[n])
            assert w == src and w.mode == "pseudonymised_controlled" and w.retention_days == 45 and w.storage_epoch == "weekly"
            assert privacy_mode.effective(floor, overrides, by_name[n]) == "encrypted"
        c.rollback()
    for n in NAMES:
        stored = q(dsn, "SELECT settings -> 'telemetry_schema' FROM cc_workspace_settings WHERE workspace_id = %s", (by_name[n],))[0][0]
        assert stored == prof
        assert q(dsn, "SELECT mode FROM cc_privacy_settings WHERE scope = %s", (by_name[n],)) == [("encrypted",)]
        assert q(dsn, "SELECT COUNT(*) FROM cc_privacy_audit WHERE workspace_id = %s AND mode_after = 'pseudonymised_controlled'", (by_name[n],))[0][0] == 1
    assert len(q(dsn, "SELECT DISTINCT department_id FROM cc_workspace_departments WHERE workspace_id IN (%s, %s, %s, 'ws_default')",
                 tuple(by_name[n] for n in NAMES))) == 1
    mem = dict(q(dsn, "SELECT workspace_id, COUNT(*) FROM cc_workspace_members GROUP BY 1"))
    assert mem.get("ws_default") and all(mem.get(by_name[n]) == mem["ws_default"] for n in NAMES)
    # each workspace has its OWN pseudonym key (derived from the workspace id): same person, same instant, four different pseudonyms
    key = bytes(range(32))
    ids = {**{n: by_name[n] for n in NAMES}, "Default": "ws_default"}
    ps = {n: _core.telemetry_pseudonymize(w, "weekly", 1_700_000_000_000, "person:alice", key) for n, w in ids.items()}
    assert len(set(ps.values())) == 4
    # a second apply right away: nothing to create, routes still waiting: no write, no audit row
    assert no_move_apply(dsn)["action"] == "waiting"
    assert q(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action LIKE 'workspaces.split_by_client%%'")[0][0] == 1
    assert q(dsn, "SELECT COUNT(*) FROM cc_client_profile_workspaces")[0][0] == 1
    # later: the routes are written, the admin's codex mapping is not
    age_workspaces(dsn)
    r2 = no_move_apply(dsn)
    assert r2["action"] == "applied" and [r["client_profile"] for r in r2["manifest"]["routes"]] == ["claude_code"] and r2["manifest"]["created"] == []
    assert dict(q(dsn, "SELECT client_profile, workspace_id FROM cc_client_profile_workspaces")) == {"claude_code": by_name["Claude Code"], "codex": "ws_other"}
    # idempotent
    assert no_move_apply(dsn)["action"] == "noop"
    assert no_move_apply(dsn)["action"] == "noop"
    assert q(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action LIKE 'workspaces.split_by_client%%'")[0][0] == 2
    assert q(dsn, "SELECT run_id::text, workspace_id FROM cc_run_workspaces ORDER BY 1") == runs_before
    # undo with the merged manifest: only what was created goes; the admin mapping and every run row stay
    m = ws.merge_manifests(res["manifest"], r2["manifest"])
    assert len(m["created"]) == 3 and len(m["routes"]) == 1
    with psycopg.connect(dsn) as c:
        u = ws.undo(c, m, "tester")
        c.commit()
    assert len(u["workspaces_removed"]) == 3 and u["routes_removed"] == 1 and u["workspaces_kept"] == []
    after_undo = snap(dsn, NM_WATCHED)
    assert diff(after_undo, before) == []
    assert dict(q(dsn, "SELECT client_profile, workspace_id FROM cc_client_profile_workspaces")) == {"codex": "ws_other"}
    assert q(dsn, "SELECT COUNT(*) FROM cc_workspace_settings WHERE workspace_id <> 'ws_default'")[0][0] == 0
    with psycopg.connect(dsn) as c:  # twice: nothing more happens
        ws.undo(c, m, "tester")
        c.commit()
    assert diff(snap(dsn, NM_WATCHED), before) == []


def test_undo_keeps_a_workspace_that_has_since_received_runs_and_its_privacy(dsn):
    make_pseudonymous(dsn)
    res = no_move_apply(dsn)
    cw = next(c for c in res["manifest"]["created"] if c["key"] == "claude_code")["workspace_id"]
    with psycopg.connect(dsn) as c:  # a run landed in it after routing started
        c.execute("INSERT INTO cc_runs (run_id, client, path) VALUES (%s, 'claude_code', 'proxy')", (rid("fresh"),))
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (rid("fresh"), cw))
        c.commit()
    with psycopg.connect(dsn) as c:
        u = ws.undo(c, res["manifest"], "tester")
        c.commit()
    assert u["workspaces_kept"] == [cw] and len(u["workspaces_removed"]) == 2
    # the kept workspace keeps its privacy: undo never loosens it
    assert q(dsn, "SELECT settings -> 'telemetry_schema' ->> 'mode' FROM cc_workspace_settings WHERE workspace_id = %s", (cw,)) == [("pseudonymised_controlled",)]
    assert q(dsn, "SELECT mode FROM cc_privacy_settings WHERE scope = %s", (cw,)) == [("encrypted",)]


def test_refuses_and_changes_nothing_when_privacy_cannot_be_reproduced(dsn):
    from context_compiler import privacy_stage
    make_pseudonymous(dsn)
    cases = {"a malformed profile": "UPDATE cc_workspace_settings SET settings = jsonb_set(settings, '{telemetry_schema}', '\"junk\"'::jsonb) "
                                    "WHERE workspace_id = 'ws_default'",
             "a profile that fails validation": "UPDATE cc_workspace_settings SET settings = jsonb_set(settings, '{telemetry_schema,version}', '999'::jsonb) "
                                                "WHERE workspace_id = 'ws_default'"}
    for label, sql in cases.items():
        with psycopg.connect(dsn) as c:
            c.execute(sql)
            c.commit()
        privacy_stage._reset_for_tests()
        before = snap(dsn, WIDE)
        with psycopg.connect(dsn) as c:
            p = ws.plan(c, ws.SOURCE, False)
            assert not p["ok"] and p["refused"]["code"] == "privacy_unreproducible" and p["create"] == [], label
            with pytest.raises(ws.SplitError) as e:
                ws.apply(c, ws.SOURCE, "tester", "local", False)
            c.rollback()
            assert e.value.code == "privacy_unreproducible", label
        assert snap(dsn, WIDE) == before, label
        assert q(dsn, "SELECT COUNT(*) FROM cc_workspaces WHERE name = ANY(%s)", (list(NAMES),))[0][0] == 0
    privacy_stage._reset_for_tests()


def test_an_existing_workspace_in_a_looser_mode_refuses_the_plan(dsn):
    make_pseudonymous(dsn)
    with psycopg.connect(dsn) as c:  # a "Codex" workspace that stores plain identifiers
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name, created_by) VALUES ('ws_plain', 'org_default', 'Codex', 't')")
        c.commit()
    before = snap(dsn, NM_WATCHED)
    with psycopg.connect(dsn) as c:
        p = ws.plan(c, ws.SOURCE, False)
        c.rollback()
    assert not p["ok"] and p["refused"]["code"] == "target_privacy"
    assert diff(snap(dsn, NM_WATCHED), before) == []


def test_a_standard_source_just_creates_plain_workspaces(dsn):
    before_settings = snap(dsn, PRIVACY_TABLES)
    res = no_move_apply(dsn)
    assert res["action"] == "applied" and all(c["privacy"] == {"telemetry_profile": False, "content_row": False} for c in res["manifest"]["created"])
    assert snap(dsn, PRIVACY_TABLES) == before_settings  # nothing to copy, nothing invented


def test_cli_dry_run_apply_waits_then_routes_then_undo(dsn, tmp_path, monkeypatch):
    make_pseudonymous(dsn)
    before = snap(dsn, NM_WATCHED)
    lines: list = []
    assert ws.run(_args(dsn, dry_run=True, no_move=True), lines.append) == 0
    assert snap(dsn, NM_WATCHED) == before and "dry run: nothing was written" in lines
    assert any("history stays in Default: 9 run(s)" in x for x in lines)
    slept: list = []
    monkeypatch.setattr(ws, "_sleep", lambda s: (slept.append(s), age_workspaces(dsn)))
    man = tmp_path / "nm.json"
    assert ws.run(_args(dsn, apply=True, no_move=True, manifest=str(man)), lines.append) == 0
    assert len(slept) == 1 and slept[0] > 30
    m = json.loads(man.read_text())
    assert m["move_history"] is False and len(m["created"]) == 3 and len(m["routes"]) == 2 and m["moved"] == []
    assert q(dsn, "SELECT COUNT(*) FROM cc_client_profile_workspaces")[0][0] == 2
    assert ws.run(_args(dsn, apply=True, no_move=True, manifest=str(man)), lines.append) == 0
    assert "nothing to do: the workspaces and the client routing already exist" in lines
    assert ws.run(_args(dsn, undo=str(man)), lines.append) == 0
    assert diff(snap(dsn, NM_WATCHED), before) == []
    # --no-wait stops after the first pass and says when to come back
    man2 = tmp_path / "nm2.json"
    assert ws.run(_args(dsn, apply=True, no_move=True, no_wait=True, manifest=str(man2)), lines.append) == 0
    assert any("run the same command again in" in x for x in lines) and q(dsn, "SELECT COUNT(*) FROM cc_client_profile_workspaces")[0][0] == 0
    assert ws.run(_args(dsn, undo=str(man2)), lines.append) == 0
    assert diff(snap(dsn, NM_WATCHED), before) == []
    # a failing manifest write commits nothing
    bad = tmp_path / "dir2"
    bad.mkdir()
    assert ws.run(_args(dsn, apply=True, no_move=True, manifest=str(bad)), lines.append) == 1
    assert diff(snap(dsn, NM_WATCHED), before) == []


def test_the_real_command_line(dsn, tmp_path, capsys):
    from context_compiler import cli
    make_pseudonymous(dsn)
    before = snap(dsn, NM_WATCHED)
    assert cli.main(["workspaces", "split-by-client", "--no-move", "--dry-run", "--dsn", dsn]) == 0
    assert "history stays in Default" in capsys.readouterr().out and snap(dsn, NM_WATCHED) == before
    man = str(tmp_path / "u.json")
    assert cli.main(["workspaces", "split-by-client", "--no-move", "--apply", "--no-wait", "--manifest", man, "--dsn", dsn]) == 0
    assert cli.main(["workspaces", "split-by-client", "--undo", man, "--dsn", dsn]) == 0
    assert diff(snap(dsn, NM_WATCHED), before) == []


def _api_checks(client, h_admin, h_viewer, dsn, shared):
    path = "/api/account/split-by-client"
    before = snap(dsn, NM_WATCHED)
    assert client.get(path + "?move_history=false", headers=h_viewer).status_code in (401, 403)
    assert client.post(path, headers=h_viewer, json={"move_history": False}).status_code in (401, 403)
    p = client.get(path + "?move_history=false", headers=h_admin).json()
    assert p["ok"] and p["move_history"] is False and p["history_stays"]["runs"] == 9
    assert client.get(path, headers=h_admin).json()["refused"]["code"] == "privacy_mode"  # the default mode still refuses
    assert diff(snap(dsn, NM_WATCHED), before) == []
    r = client.post(path, headers=h_admin, json={"move_history": False})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["action"] == "applied" and out["moved"] == {} and len(out["manifest"]["created"]) == 3
    assert q(dsn, "SELECT COUNT(*) FROM cc_run_workspaces WHERE workspace_id <> 'ws_default' AND workspace_id <> 'ws_other'")[0][0] == 0
    assert q(dsn, "SELECT COUNT(*) FROM cc_privacy_settings WHERE scope <> 'ws_default' AND scope <> 'org'")[0][0] == 3
    assert q(dsn, "SELECT COUNT(*) FROM cc_workspace_settings WHERE workspace_id <> 'ws_default'")[0][0] == 3
    manifest = out["manifest"]
    if not shared:
        w = client.post(path, headers=h_admin, json={"move_history": False}).json()
        assert w["action"] == "waiting" and w["wait_s"] > 0
        age_workspaces(dsn)
        r2 = client.post(path, headers=h_admin, json={"move_history": False}).json()
        assert r2["action"] == "applied" and len(r2["manifest"]["routes"]) == 2
        manifest = ws.merge_manifests(manifest, r2["manifest"])
    else:
        age_workspaces(dsn)
        # shared mode: a request names its workspace by its token, so no routing row is ever written
        assert client.post(path, headers=h_admin, json={"move_history": False}).json()["action"] == "noop"
        assert q(dsn, "SELECT COUNT(*) FROM cc_client_profile_workspaces")[0][0] == 0
    u = client.post(path + "/undo", headers=h_admin, json={"manifest": manifest})
    assert u.status_code == 200, u.text
    assert len(u.json()["workspaces_removed"]) == 3
    assert diff(snap(dsn, NM_WATCHED), before) == []


def test_admin_api_local_install(monkeypatch):
    import _local_ws_world as lw
    from context_compiler.dashboard.auth import Role
    with scratch_dsn("cc_split_nm_api") as dsn:
        w = lw.make_world(monkeypatch, dsn)
        seed(dsn)
        make_pseudonymous(dsn)
        viewer = lw.account(w.app, dsn, Role.VIEWER, member="viewer")
        _api_checks(w.client, w.h(w.admin), w.h(viewer), dsn, shared=False)


def test_admin_api_shared_install_under_the_tenant_role(monkeypatch):
    from context_compiler import workspace_store as wstore
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    from _dash import auth, make_user, remote_client
    import _local_ws_world as lw
    with scratch_dsn("cc_split_nm_sh") as dsn:
        lw.prepare(dsn)
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        seed(dsn)
        make_pseudonymous(dsn)
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as c:
            wstore.mirror_users(c, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            c.commit()
        client = remote_client(app)
        _api_checks(client, auth(admin.token), auth(viewer.token), dsn, shared=True)
