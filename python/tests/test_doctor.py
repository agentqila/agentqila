"""`agentqila doctor` (OC2): the facts gatherer with fakes for every check state (pass, warn, fail, not
applicable), the exit codes, the JSON shape, the guarantee that no secret value reaches the output, the deadline and
read-only behaviour. The verdict rules themselves are Rust tests (crates/cc-scale/src/doctor.rs)."""
from __future__ import annotations

import io
import json
import os
import re
import time

import pytest

from context_compiler import cli, doctor

SECRETS = {
    "CC_SECRET_KEY": "sekret-secret-key-111",
    "CC_VAULT_KEY": "sekret-vault-key-222",
    "CC_CHECKPOINT_KEY": "sekret-checkpoint-333",
    "CC_SINGLE_USE_KEY": "sekret-single-444",
    "CC_ENCRYPTION_KEY": "sekret-enc-key-555",
    "CC_PROXY_DSN": "postgresql://cc:sekret-dsn-666@127.0.0.1:1/ccdb",
    "CC_ADMIN_PASSWORD": "sekret-admin-777",
    "CC_DASHBOARD_PUSH_TOKEN": "sekret-push-888",
    "ANTHROPIC_API_KEY": "sk-ant-sekret-999",
    "OPENAI_API_KEY": "sk-sekret-000",
    "CC_PROXY_PORT": "sekret-port-abc",  # a bad value of a judged setting
    "CC_PROXY_PROT": "sekret-typo-def",  # a typo'd name with a secret-looking value
    "CC_OUTBOUND_PROXY": "http://user:sekret-pw-ghi@169.254.169.254:3128",
}


DISCOVER_CALLS = []


@pytest.fixture(autouse=True)
def _no_real_stack(monkeypatch):
    """Hermetic: `cli doctor` calls local_stack.discover() (cli.py), which would point the doctor at a real running
    stack (:8760 / :8741). Every test here sees no stack recorded."""
    from context_compiler import local_stack

    def discover(home=None):
        DISCOVER_CALLS.append(home)
        return None

    monkeypatch.setattr(local_stack, "discover", discover)
    yield


class FakeHttp:
    """`get(url)` / `head(url)` answered from a table of `{path-suffix: (status, body)}`; a miss is unreachable."""

    def __init__(self, table=None):
        self.table, self.calls = table or {}, []

    def _answer(self, url, method):
        self.calls.append((method, url))
        for suffix, ans in self.table.items():
            if url.endswith(suffix):
                return ans
        return None, None

    def get(self, url):
        return self._answer(url, "GET")

    def head(self, url):
        return self._answer(url, "HEAD")


def healthy_status(**over):
    st = {"version": {"version": doctor._core and __import__("context_compiler.versioning", fromlist=["x"]).info()["version"],
                      "core": "x", "commit": "unknown", "match": True},
          "core_build": {"status": "match", "warnings": []}, "loader": {"failures": 0, "last_error": None, "rules_error": None},
          "guard_enabled": True, "tool_decisions": {"enabled": True, "recording": True, "exported": False},
          "secret_guard": {"available": True, "missing": []}, "content_recording": {"store_content": False,
                                                                                    "content_protection": None, "debug_log": False}}
    st.update(over)
    return st


def healthy_http(status=None):
    return FakeHttp({"/__cc_live": (200, {"live": True}), "/__cc_ready": (200, {"ready": True, "checks": []}),
                     "/__cc_status": (200, status or healthy_status()), "/api/live": (200, {"live": True}),
                     "/api/ready": (200, {"ready": True, "checks": []}), "/api/health": (200, {"install_mode": "local"})})


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeConn:
    """A read-only fake session: answers the doctor's SELECTs from a state dict and refuses anything but SELECT."""

    def __init__(self, state):
        self.state, self.sql = state, []

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.sql.append(s)
        assert s.upper().startswith("SELECT"), s
        if "to_regclass" in s:
            return FakeCursor([(params[0] not in self.state.get("missing", ()),)])
        if "FROM cc_schema_migrations" in s:
            return FakeCursor([(self.state.get("migrations", 4),)])
        if "FROM cc_dataplane_replicas" in s:
            return FakeCursor(self.state.get("replicas", []))
        if s.startswith("SELECT EXTRACT(EPOCH FROM clock_timestamp())"):
            return FakeCursor([(time.time() + self.state.get("skew", 0.0),)])
        if "FROM cc_privacy_settings" in s:
            return FakeCursor(self.state.get("privacy", []))
        if "FROM cc_organizations" in s:
            return FakeCursor([(bool(self.state.get("several_orgs", False)),)])
        if "FROM cc_sso_accounts" in s:
            return FakeCursor([(1,)] if params[0] in self.state.get("sso", ()) else [])
        if "FROM cc_principals" in s:
            return FakeCursor([])
        raise AssertionError("unexpected SQL: " + s)

    def rollback(self):
        pass

    def close(self):
        pass


def gatherer(tmp_path, env=None, http=None, db=None, **kw):
    e = {"CC_PROXY_PORT": "18760", "CC_DASHBOARD_PORT": "18741"}
    e.update(env or {})
    conns = []

    def connect(dsn):
        if db is None:
            raise OSError("down")
        c = FakeConn(db)
        conns.append(c)
        return c

    g = doctor.Gatherer(e, http=http or healthy_http(), connect=connect, home=tmp_path, dsn=kw.pop("dsn", "postgresql://x/y" if db is not None else ""),
                        disk_free=kw.pop("disk_free", lambda p: 50 << 30), **kw)
    g.conns = conns
    return g


def by_id(results):
    return {r["id"]: r for r in results}


def run(g, only=None):
    return by_id(doctor.run_checks(g, only))


# ── local mode: everything gathers, shared tables are not applicable ────────────────────────────────────────────────

def test_local_mode_healthy_install_passes_and_skips_shared_checks(tmp_path):
    r = run(gatherer(tmp_path))
    assert r["database"]["status"] == "na"
    for cid in ("proxy", "proxy_status", "dashboard", "build", "config", "ports", "content"):
        assert r[cid]["status"] == "pass", (cid, r[cid])
    for cid in ("keys", "replicas", "clock"):
        assert r[cid]["status"] == "na", cid
    assert r["provider_network"]["status"] == "na" and r["provider_network"]["code"] == "needs_network"


def test_exit_code_zero_one_two(tmp_path):
    out = io.StringIO()
    assert doctor.doctor_cli(as_json=True, only=["proxy", "dashboard", "config"], gatherer=gatherer(tmp_path), out=out) == 0
    out = io.StringIO()
    warn = gatherer(tmp_path, env={"CC_PROXY_GUARD": "false"})
    assert doctor.doctor_cli(as_json=True, only=["config"], gatherer=warn, out=out) == 1
    out = io.StringIO()
    down = gatherer(tmp_path, http=FakeHttp())
    assert doctor.doctor_cli(as_json=True, only=["proxy"], gatherer=down, out=out) == 2
    assert json.loads(out.getvalue())["exit"] == 2


def test_proxy_down_is_a_failure_dashboard_down_a_warning_and_nothing_else_is_probed(tmp_path):
    http = FakeHttp()
    r = run(gatherer(tmp_path, http=http), ["proxy", "dashboard", "proxy_status"])
    assert (r["proxy"]["status"], r["proxy"]["code"]) == ("fail", "unreachable")
    assert (r["dashboard"]["status"], r["dashboard"]["code"]) == ("warn", "dashboard_down")
    assert r["proxy_status"]["status"] == "na"
    assert [c for c in http.calls if c[1].endswith("/__cc_ready")] == []  # live first; no more waiting


def test_proxy_not_ready_draining_and_status_findings(tmp_path):
    http = healthy_http()
    http.table["/__cc_ready"] = (503, {"ready": False, "checks": ["policy_not_loaded"]})
    r = run(gatherer(tmp_path, http=http), ["proxy"])
    assert r["proxy"]["status"] == "fail" and "policy_not_loaded" in r["proxy"]["items"]
    http.table["/__cc_ready"] = (503, {"ready": False, "checks": ["draining"]})
    assert run(gatherer(tmp_path, http=http), ["proxy"])["proxy"]["status"] == "warn"
    bad = healthy_status(core_build={"status": "stale", "warnings": []}, guard_enabled=False,
                         loader={"failures": 3, "last_error": "OSError", "rules_error": None},
                         tool_decisions={"enabled": False})
    bad["version"]["match"] = False
    r = run(gatherer(tmp_path, http=healthy_http(bad)), ["proxy_status"])["proxy_status"]
    assert r["status"] == "fail"
    assert {"core_mismatch", "core_stale", "guard_off", "loader_failures", "tool_decisions_off"} <= set(r["items"])


def test_build_check_compares_the_proxy_commit(tmp_path):
    from context_compiler import versioning
    me = versioning.info()
    if me["commit"] == "unknown":
        pytest.skip("this core has no build commit to compare")
    st = healthy_status()
    st["version"] = {**st["version"], "commit": "0" * 12}
    r = run(gatherer(tmp_path, http=healthy_http(st)), ["build"])["build"]
    assert r["status"] == "warn" and r["code"] == "proxy_other_build"


# ── shared mode: database, keys, clock, replicas ────────────────────────────────────────────────────────────────────

def replica(rid, fps, age=1.0, ready=True, errors=0):
    return (rid, "proxy", fps, ready, age, errors)


FP = {"checkpoint": "aaaaaaaa", "vault": "bbbbbbbb", "single_use": "cccccccc", "token_secret": "dddddddd"}


def test_shared_healthy(tmp_path):
    db = {"replicas": [replica("px_a", FP), replica("px_b", FP)]}
    r = run(gatherer(tmp_path, db=db, mode="shared"))
    for cid in ("database", "keys", "clock", "replicas"):
        assert r[cid]["status"] == "pass", (cid, r[cid])
    assert "4 migrations" in r["database"]["detail"]


def test_shared_without_database_is_a_failure_local_is_not_applicable(tmp_path):
    assert run(gatherer(tmp_path, mode="shared"), ["database"])["database"]["code"] == "db_not_configured"
    assert run(gatherer(tmp_path, mode="local"), ["database"])["database"]["status"] == "na"


def test_database_unreachable_and_schema_missing(tmp_path):
    g = gatherer(tmp_path, dsn="postgresql://x/y")  # connect raises
    assert run(g, ["database", "clock"])["database"]["code"] == "db_unreachable"
    r = run(gatherer(tmp_path, db={"missing": ("cc_runs",)}), ["database"])["database"]
    assert (r["status"], r["code"]) == ("fail", "schema_missing") and r["items"][0]["name"] == "cc_runs"


def test_key_fingerprints_disagree(tmp_path):
    other = dict(FP, vault="eeeeeeee")
    db = {"replicas": [replica("px_a", FP), replica("px_b", other)]}
    r = run(gatherer(tmp_path, db=db, mode="shared"), ["keys"])["keys"]
    assert (r["status"], r["code"]) == ("fail", "key_mismatch")
    assert r["items"] == [{"code": "key_mismatch", "name": "vault"}]
    text = json.dumps(r)
    assert "eeeeeeee" not in text and "bbbbbbbb" not in text
    allowed = run(gatherer(tmp_path, db=db, mode="shared", env={"CC_ALLOW_KEY_MISMATCH": "1"}), ["keys"])["keys"]
    assert allowed["status"] == "warn"


def test_key_mismatch_reported_by_the_proxy_status_counts_too(tmp_path):
    st = healthy_status(scale={"keys": {"mismatch": ["single_use"]}})
    db = {"replicas": [replica("px_a", FP)]}
    r = run(gatherer(tmp_path, http=healthy_http(st), db=db, mode="shared"), ["keys"])["keys"]
    assert r["status"] == "fail" and r["items"][0]["name"] == "single_use"


def test_clock_skew_against_the_database(tmp_path):
    assert run(gatherer(tmp_path, db={"skew": 0.2}), ["clock"])["clock"]["status"] == "pass"
    assert run(gatherer(tmp_path, db={"skew": 6.0}), ["clock"])["clock"]["status"] == "warn"
    r = run(gatherer(tmp_path, db={"skew": -120.0}), ["clock"])["clock"]
    assert (r["status"], r["code"]) == ("fail", "clock_skew_large")


def test_replica_rows(tmp_path):
    db = {"replicas": [replica("px_a", FP, ready=False), replica("px_b", FP, age=300.0), replica("px_c", FP, errors=2)]}
    r = run(gatherer(tmp_path, db=db, mode="shared"), ["replicas"])["replicas"]
    names = {(i["code"], i["name"]) for i in r["items"]}
    assert names == {("replica_not_ready", "px_a"), ("replica_silent", "px_b"), ("replica_sync_errors", "px_c")}
    assert run(gatherer(tmp_path, db={"replicas": []}, mode="shared"), ["replicas"])["replicas"]["code"] == "replicas_none"


def test_only_selects_checks(tmp_path):
    assert [r["id"] for r in doctor.run_checks(gatherer(tmp_path), ["ports", "tls"])] == ["ports", "tls"]


# ── files, config, outbound, ports, disk, content, providers ────────────────────────────────────────────────────────

@pytest.mark.skipif(os.name != "posix", reason="file modes are meaningful on POSIX only")
def test_key_file_permissions(tmp_path):
    d = tmp_path / ".context-compiler"
    d.mkdir()
    (d / "vault.key").write_text("not-a-real-key")
    (d / "vault.key").chmod(0o644)
    (d / "checkpoint.key").write_text("not-a-real-key")
    (d / "checkpoint.key").chmod(0o600)
    r = run(gatherer(tmp_path), ["key_files"])["key_files"]
    assert r["status"] == "warn" and r["items"] == [{"code": "key_file_open_perms", "name": "vault"}]


def test_key_files_on_a_platform_without_modes_are_not_applicable(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.os, "name", "nt")
    assert run(gatherer(tmp_path), ["key_files"])["key_files"]["status"] == "na"


def test_key_file_contents_are_never_read(tmp_path, monkeypatch):
    d = tmp_path / ".context-compiler"
    d.mkdir()
    (d / "vault.key").write_text("x")
    opened = []
    real = type(d / "vault.key").read_text
    monkeypatch.setattr(type(d), "read_text", lambda self, *a, **k: opened.append(str(self)) or real(self, *a, **k))
    run(gatherer(tmp_path), ["key_files"])
    assert not any(p.endswith(".key") for p in opened)


def test_config_findings_and_never_a_value(tmp_path):
    r = run(gatherer(tmp_path, env=SECRETS), ["config"])["config"]
    names = {(i["code"], i["name"]) for i in r["items"]}
    assert ("bad_value", "CC_PROXY_PORT") in names and ("unknown_name", "CC_PROXY_PROT") in names
    assert r["status"] == "fail"
    assert [i for i in r["items"] if i["name"] == "CC_PROXY_PROT"][0]["suggest"] == "CC_PROXY_PORT"
    for v in SECRETS.values():
        assert v not in json.dumps(r)


def test_outbound_settings(tmp_path):
    assert run(gatherer(tmp_path), ["outbound"])["outbound"]["status"] == "na"
    bad = run(gatherer(tmp_path, env={"CC_OUTBOUND_PROXY": "ftp://nope"}), ["outbound"])["outbound"]
    assert (bad["status"], bad["items"][0]["name"]) == ("fail", "CC_OUTBOUND_PROXY")
    ok = run(gatherer(tmp_path, env={"CC_OUTBOUND_PROXY": "http://10.0.0.5:3128"}), ["outbound"])["outbound"]
    assert ok["status"] == "pass"
    t = run(gatherer(tmp_path, env={"CC_TRUSTED_PROXIES": "10.0.0.0/8, nonsense"}), ["outbound"])["outbound"]
    assert t["code"] == "trusted_invalid"
    assert run(gatherer(tmp_path, env={"CC_TRUSTED_PROXIES": "0.0.0.0/0"}), ["outbound"])["outbound"]["status"] == "warn"


def test_ports_and_tls(tmp_path):
    assert run(gatherer(tmp_path), ["ports"])["ports"]["status"] == "pass"
    same = run(gatherer(tmp_path, env={"CC_DASHBOARD_PORT": "18760"}), ["ports"])["ports"]
    assert same["code"] == "port_collision"
    bad = run(gatherer(tmp_path, env={"CC_PROXY_PORT": "99999"}), ["ports"])["ports"]
    assert bad["code"] == "port_invalid"
    assert run(gatherer(tmp_path), ["tls"])["tls"]["status"] == "na"
    open_bind = {"CC_PROXY_HOST": "0.0.0.0"}
    assert run(gatherer(tmp_path, env=open_bind), ["tls"])["tls"]["status"] == "warn"
    assert run(gatherer(tmp_path, env=open_bind, tls_terminated=True), ["tls"])["tls"]["status"] == "pass"


def test_disk_free(tmp_path):
    assert run(gatherer(tmp_path), ["disk"])["disk"]["status"] == "pass"
    low = run(gatherer(tmp_path, disk_free=lambda p: 300 << 20, backup_dir=str(tmp_path / "dumps")), ["disk"])["disk"]
    assert low["status"] == "warn" and {i["name"] for i in low["items"]} == {"state", "backup"}
    assert run(gatherer(tmp_path, disk_free=lambda p: 1 << 20), ["disk"])["disk"]["status"] == "fail"

    def boom(p):
        raise OSError("x")
    assert run(gatherer(tmp_path, disk_free=boom), ["disk"])["disk"]["code"] == "disk_unknown"


def test_content_and_privacy_state(tmp_path):
    st = healthy_status(content_recording={"store_content": True, "content_protection": "tokenized", "debug_log": False})
    r = run(gatherer(tmp_path, http=healthy_http(st)), ["content"])["content"]
    assert r["status"] == "pass" and "tokenized" in r["detail"]
    r = run(gatherer(tmp_path, env={"CC_PRIVACY_MODE": "sealed"}), ["content"])["content"]
    assert r["code"] == "privacy_no_key"
    # a workspace row stricter than the floor wins
    r = run(gatherer(tmp_path, db={"privacy": [("org", "encrypted")]}), ["content"])["content"]
    assert r["code"] == "privacy_no_key"


def test_provider_keys_report_presence_only(tmp_path):
    assert run(gatherer(tmp_path), ["provider_keys"])["provider_keys"]["status"] == "na"
    r = run(gatherer(tmp_path, env=SECRETS), ["provider_keys"])["provider_keys"]
    assert r["status"] == "pass" and "sk-" not in json.dumps(r)


def test_provider_network_only_with_the_flag_and_only_a_head(tmp_path):
    http = healthy_http()
    http.table["api.anthropic.com/"] = (401, None)  # any answer proves the route
    g = gatherer(tmp_path, http=http, network=True)
    r = run(g, ["provider_network"])["provider_network"]
    assert r["status"] == "pass"
    assert [c for c in http.calls if "anthropic" in c[1]] == [("HEAD", "https://api.anthropic.com/")]
    down = run(gatherer(tmp_path, http=FakeHttp(), network=True), ["provider_network"])["provider_network"]
    assert down["status"] == "warn"
    quiet = FakeHttp()
    run(gatherer(tmp_path, http=quiet), ["provider_network"])
    assert quiet.calls == []  # no flag, no request


# ── output guarantees ───────────────────────────────────────────────────────────────────────────────────────────────

def test_no_output_carries_a_secret_value(tmp_path, capsys):
    db = {"replicas": [replica("px_a", FP), replica("px_b", dict(FP, vault="eeeeeeee"))]}
    for as_json in (True, False):
        g = gatherer(tmp_path, env=SECRETS, db=db, mode="shared")
        out = io.StringIO()
        doctor.doctor_cli(as_json=as_json, only=None, gatherer=g, out=out)
        text = out.getvalue() + capsys.readouterr().out + capsys.readouterr().err
        for name, v in SECRETS.items():
            assert v not in text, f"{name} value reached the output"
        assert not any(fp in text for fp in ("aaaaaaaa", "bbbbbbbb", "eeeeeeee"))
        assert "sekret" not in text and "sk-ant" not in text


def test_secret_named_variables_value_never_in_any_verdict_field(tmp_path):
    env = {k: v for k, v in SECRETS.items() if re.search(r"KEY|SECRET|TOKEN|PASSWORD|DSN|PROXY$", k)}
    for r in doctor.run_checks(gatherer(tmp_path, env=env)):
        blob = json.dumps(r)
        for v in env.values():
            assert v not in blob


def test_json_schema(tmp_path):
    out = io.StringIO()
    doctor.doctor_cli(as_json=True, only=None, gatherer=gatherer(tmp_path), out=out)
    doc = json.loads(out.getvalue())
    assert set(doc) == {"schema", "mode", "exit", "summary", "checks"}
    assert doc["schema"] == 1 and doc["mode"] == "local" and doc["exit"] in (0, 1, 2)
    assert set(doc["summary"]) == {"pass", "warn", "fail", "na"}
    assert sum(doc["summary"].values()) == len(doc["checks"])
    for c in doc["checks"]:
        assert set(c) == {"id", "status", "code", "items", "detail"}
        assert c["status"] in ("pass", "warn", "fail", "na")
        assert isinstance(c["code"], str) and isinstance(c["items"], list) and isinstance(c["detail"], str)
    from context_compiler import _core
    assert [c["id"] for c in doc["checks"]] == _core.doctor_checks()


def test_table_output_lists_every_check_and_the_exit_code(tmp_path):
    out = io.StringIO()
    code = doctor.doctor_cli(as_json=False, only=None, gatherer=gatherer(tmp_path, env={"CC_PROXY_PROT": "1"}), out=out)
    text = out.getvalue()
    assert code == 1 and "Exit code 1" in text
    assert "did you mean CC_PROXY_PORT?" in text
    from context_compiler import _core
    assert all(c in text for c in _core.doctor_checks())


# ── behaviour: bounded, read-only, a broken check never a traceback ─────────────────────────────────────────────────

def test_a_check_that_hangs_is_a_timeout_not_a_hang(tmp_path):
    g = gatherer(tmp_path)
    g.facts_disk = lambda: time.sleep(5)
    t0 = time.monotonic()
    res = by_id(doctor.run_checks(g, ["ports", "disk"], deadline_s=0.4))
    assert time.monotonic() - t0 < 2.0
    assert (res["disk"]["status"], res["disk"]["code"]) == ("warn", "timeout")
    assert res["ports"]["status"] == "pass"


def test_a_check_that_raises_is_a_fail_with_the_type_name_only(tmp_path):
    g = gatherer(tmp_path)

    def boom():
        raise ValueError("secret detail sekret-xyz")
    g.facts_ports = boom
    r = run(g, ["ports"])["ports"]
    assert (r["status"], r["code"]) == ("fail", "check_error")
    assert "ValueError" in r["detail"] and "sekret" not in json.dumps(r)


def test_the_database_session_only_selects(tmp_path):
    g = gatherer(tmp_path, db={"replicas": [replica("px_a", FP)]}, mode="shared")
    run(g)
    assert g.conns, "the database was not used"
    assert all(s.upper().startswith("SELECT") for c in g.conns for s in c.sql)
    assert len(g.conns) == 1  # one session for every check that needs the database


def test_http_is_get_or_head_only(tmp_path):
    http = healthy_http()
    run(gatherer(tmp_path, http=http, network=True))
    assert {m for m, _ in http.calls} <= {"GET", "HEAD"}


def test_the_cli_entry_point_runs_and_returns_the_exit_code(monkeypatch, capsys):
    for k in list(os.environ):
        if k.startswith("CC_") and k != "CC_CORE_STRICT":
            monkeypatch.delenv(k)
    monkeypatch.setenv("CC_PROXY_PORT", "1")  # nothing listens: never the real proxy
    monkeypatch.setenv("CC_DASHBOARD_PORT", "2")
    monkeypatch.setenv("CC_PROXY_NO_DB", "1")
    before = len(DISCOVER_CALLS)
    code = cli.main(["doctor", "--json", "--only", "ports,proxy,config", "--dsn", ""])
    doc = json.loads(capsys.readouterr().out)
    assert code == doc["exit"] == 2
    assert {c["id"]: c["status"] for c in doc["checks"]} == {"proxy": "fail", "config": "pass", "ports": "pass"}
    assert len(DISCOVER_CALLS) > before, "the CLI asked the stubbed discover, never the real one"


def test_stack_discovery_is_stubbed_in_this_module():
    from context_compiler import local_stack
    before = len(DISCOVER_CALLS)
    assert local_stack.discover() is None
    assert len(DISCOVER_CALLS) == before + 1, "local_stack.discover is the real one: a test could probe a live stack"


# ── compression.level_o0 (diagnosis 2026-12-14, fix round 1) ────────────────────────────────────────────────────────

def test_level_o0_profiles_warn_by_name(tmp_path, monkeypatch):
    from context_compiler import client_profiles
    table = {"clients": {"ci_bot": {"level": "O0"}, "claude_code": {"level": "O2"}}, "default_client": {"level": "O1"}}
    monkeypatch.setattr(client_profiles, "effective", lambda: table)
    r = run(gatherer(tmp_path), ["compression.level_o0"])["compression.level_o0"]
    assert (r["status"], r["code"]) == ("warn", "level_o0_profiles")
    assert [i["name"] for i in r["items"]] == ["ci_bot"]
    monkeypatch.setattr(client_profiles, "effective", lambda: {"clients": {}, "default_client": {"level": "O0"}})
    r = run(gatherer(tmp_path), ["compression.level_o0"])["compression.level_o0"]
    assert [i["name"] for i in r["items"]] == ["default"]


# ── install.admins (install-scope review, fix round 1) ──────────────────────────────────────────────────────────────

def _install_admins(tmp_path, env, db, users):
    g = gatherer(tmp_path, env={"CC_INSTALL_MODE": "shared", **env}, db=db)
    g.user_lookup = users.get
    return run(g, ["install.admins"])["install.admins"]


def test_install_admins_one_org_and_local_are_not_applicable(tmp_path):
    assert run(gatherer(tmp_path, env={"CC_INSTALL_MODE": "local"}), ["install.admins"])["install.admins"]["status"] == "na"
    assert _install_admins(tmp_path, {}, {"several_orgs": False}, {})["code"] == "install_admins_one_org"


def test_install_admins_default_warns_and_a_bad_name_fails(tmp_path):
    from types import SimpleNamespace as NS
    admin = NS(active=True, role="admin")
    r = _install_admins(tmp_path, {}, {"several_orgs": True}, {"admin": admin})
    assert (r["status"], r["code"]) == ("warn", "install_admins_default")
    r = _install_admins(tmp_path, {"CC_INSTALL_ADMINS": "ops,gone,viewer"}, {"several_orgs": True},
                        {"ops": admin, "viewer": NS(active=True, role="viewer")})
    assert (r["status"], r["code"]) == ("fail", "install_admin_invalid")
    assert sorted(i["name"] for i in r["items"]) == ["gone", "viewer"]
    r = _install_admins(tmp_path, {"CC_INSTALL_ADMINS": "ops"}, {"several_orgs": True, "sso": ["ops"]}, {"ops": admin})
    assert r["status"] == "fail"  # an SSO-made account is never an install administrator
    assert _install_admins(tmp_path, {"CC_INSTALL_ADMINS": "ops"}, {"several_orgs": True}, {"ops": admin})["status"] == "pass"
