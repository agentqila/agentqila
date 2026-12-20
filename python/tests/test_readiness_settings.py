"""Task readiness R4: settings (plan B9). The install config with aliases, the admin minimum that lower scopes may
only tighten above, the workspace override route (GET/PUT /api/settings/readiness, audited), the proxy honouring the
effective mode per workspace, and the invariant that readiness Off leaves the guard running."""
from __future__ import annotations

import json

import pytest

import proxy_session as ps
from _scratch_pg import requires_postgres
from context_compiler import rls
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.readiness import config as rc
from context_compiler.trace import TraceWriter


def _cfg(tmp_path, top):
    f = tmp_path / "cc.config.json"
    f.write_text(json.dumps(top), encoding="utf-8")
    return f


# ── install config ──

def test_without_a_readiness_key_the_ask_first_mode_is_the_alias(tmp_path):
    f = _cfg(tmp_path, {"prompt_scoring": {"enabled": True, "ask_first": "shadow"}})
    c = rc.ReadinessConfig.load(f, PromptScoringConfig.load(f))
    assert (c.mode, c.minimum, c.alias, c.explicit) == ("warn", "off", "shadow", False)
    assert "shadow" in c.startup_note() and "warn" in c.startup_note()


def test_an_explicit_readiness_key_wins_and_names_the_minimum(tmp_path):
    f = _cfg(tmp_path, {"prompt_scoring": {"ask_first": "shadow"},
                        "readiness": {"mode": "block", "minimum_mode": "local"}})
    c = rc.ReadinessConfig.load(f, PromptScoringConfig.load(f))
    assert (c.mode, c.minimum, c.alias, c.explicit) == ("review", "local", "block", True)


def test_an_invalid_install_value_falls_back_and_says_so(tmp_path):
    f = _cfg(tmp_path, {"readiness": {"mode": "loud", "minimum_mode": "nope"}})
    c = rc.ReadinessConfig.load(f, PromptScoringConfig.load(f))
    assert (c.mode, c.minimum) == ("off", "off") and len(c.errors) == 2


def test_effective_mode_clamps_to_the_minimum_and_profiles_only_tighten():
    assert rc.resolve("warn", "local", workspace="off") == {"mode": "local", "scope": "minimum", "clamped": True,
                                                          "install_alias": False}
    assert rc.resolve("warn", "off", workspace="local")["mode"] == "local"
    assert rc.resolve("warn", "off", profile="review")["scope"] == "profile"
    assert rc.resolve("shadow", "off")["install_alias"] is True


def test_validate_override_is_tighten_only_above_the_minimum():
    assert rc.validate_override({"mode": "warn"}, minimum="local") == []
    assert rc.validate_override({}, minimum="local") == []
    assert rc.validate_override({"mode": "off"}, minimum="local") == ["install_forbids: mode below the minimum local"]
    assert rc.validate_override({"mode": "loud"}, minimum="off")[0].startswith("mode:")
    assert rc.validate_override({"mode": "warn", "extra": 1}, minimum="off") == ["unknown field: extra"]


def test_cc_readiness_settings_is_workspace_scoped():
    assert rls.TENANCY.get("cc_readiness_settings") == "direct"


def test_route_permissions_and_scope():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("GET", "/api/settings/readiness")] == "read"
    assert access.ROUTE_PERMISSIONS[("PUT", "/api/settings/readiness")] == "config"
    assert scope.ROUTE_SCOPES[("PUT", "/api/settings/readiness")] == scope.WORKSPACE


# ── the proxy: effective mode per workspace, and Off keeps the guard ──

TOOLS = [{"name": "Read", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}]


def test_proxy_mode_follows_install_alias_and_workspace_override(monkeypatch):
    proxy = ps.load_proxy("cc_readiness_r4_mode")
    monkeypatch.setattr(proxy.PROMPT_CFG, "ask_first", "shadow")
    monkeypatch.setattr(proxy, "READINESS_CFG", rc.ReadinessConfig(mode="warn", minimum="local"))
    assert proxy._readiness_mode("") == "warn"
    proxy._READINESS_OVERRIDES.put("ws_a", "off")  # below the minimum: clamped
    assert proxy._readiness_mode("ws_a") == "local"
    proxy._READINESS_OVERRIDES.put("ws_b", "review")
    assert proxy._readiness_mode("ws_b") == "review"
    # no explicit readiness key: the live ask_first value (as the R0 harness toggles it) is the install mode
    monkeypatch.setattr(proxy, "READINESS_CFG", rc.ReadinessConfig(mode="warn", minimum="off", explicit=False))
    monkeypatch.setattr(proxy.PROMPT_CFG, "ask_first", "local")
    assert proxy._readiness_mode("") == "local"


def test_readiness_off_keeps_the_secret_guard(monkeypatch):
    """Off disables only readiness (B9 invariant): the secret guard step still runs and still finds the secret
    (Claude Code traffic: warn mode, test_proxy_trace)."""
    from embedded_golden import SECRET
    proxy = ps.load_proxy("cc_readiness_r4_off_guard")
    sink = ps.Sink()
    session = ps.start(proxy, monkeypatch, TraceWriter(sink))
    monkeypatch.setattr(proxy, "READINESS_CFG", rc.ReadinessConfig(mode="off", minimum="off"))
    try:
        status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 64, "tools": TOOLS, "messages": [
            {"role": "user", "content": f"deploy with key {SECRET} please"}]})
        assert session.settle(1)
    finally:
        session.close()
    steps = {r["component"]: r for r in sink.rows}
    assert steps["secret_guard"]["action"] in ("warned", "blocked"), steps["secret_guard"]
    assert "ask_first" not in steps or steps["ask_first"]["action"] == "skipped"


# ── Postgres: the route ──

@requires_postgres
def test_settings_route_get_put_audit_and_refusals(monkeypatch, tmp_path):
    import psycopg
    from test_delegation_api import _client, _db, dsn as _dsn_fixture  # noqa: F401
    from _scratch_pg import scratch_dsn
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.setattr(rc, "install_config", lambda: rc.ReadinessConfig(mode="warn", minimum="local"))
    with scratch_dsn("cc_rdy") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        c = _client(monkeypatch, _db(dsn))
        s = c.get("/api/settings/readiness").json()
        assert s["install"] == {"mode": "warn", "minimum": "local", "alias": None}
        assert s["effective"]["mode"] == "warn" and s["override"] == {} and s["modes"] == ["off", "local", "warn",
                                                                                           "review"]
        bad = c.put("/api/settings/readiness", json={"mode": "off"})
        assert bad.status_code == 422 and bad.json()["error"] == "install_forbids"
        assert c.put("/api/settings/readiness", json={"mode": "loud"}).status_code == 422
        assert c.put("/api/settings/readiness", json=["x"]).status_code == 400
        ok = c.put("/api/settings/readiness", json={"mode": "review"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["effective"] == {"mode": "review", "scope": "workspace", "clamped": False,
                                          "install_alias": False}
        assert ok.json()["updated_by"] == "test"
        cleared = c.put("/api/settings/readiness", json={})
        assert cleared.json()["effective"]["scope"] == "install"
        with psycopg.connect(dsn) as conn:
            n = conn.execute("SELECT COUNT(*) FROM cc_audit_log WHERE action = 'readiness_settings_change'"
                             ).fetchone()[0]
        assert n == 2


# ── overrides: preloaded at start, a queue drop keeps the known value ──

class _Pool:
    def __init__(self, rows):
        self.rows = rows

    def connection(self):
        pool = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                class R:
                    def fetchall(self_inner):
                        return pool.rows

                    def fetchone(self_inner):
                        return next(((s,) for w, s in pool.rows if w == (params or [None])[0]), None)
                return R()
        return C()


class _Sink:
    def __init__(self, rows):
        self._pool = _Pool(rows)


class _Worker:
    def __init__(self):
        self.jobs = []

    def submit(self, fn):
        self.jobs.append(fn)
        return True

    def observe(self, *a, **k):
        pass


def test_overrides_are_preloaded_and_a_drop_keeps_the_known_value(monkeypatch):
    proxy = ps.load_proxy("cc_readiness_r4_preload")
    w = _Worker()
    monkeypatch.setattr(proxy, "pg_sink", _Sink([("ws_rev", {"mode": "review"}), ("ws_off", {"mode": "off"})]))
    monkeypatch.setattr(proxy, "prompt_scoring", w)
    monkeypatch.setattr(proxy, "READINESS_CFG", rc.ReadinessConfig(mode="warn", minimum="off"))
    ov = proxy._ReadinessOverrides()
    monkeypatch.setattr(proxy, "_READINESS_OVERRIDES", ov)
    ov.preload()
    for fn in w.jobs:
        fn()
    w.jobs.clear()
    assert proxy._readiness_mode("ws_rev") == "review" and proxy._readiness_mode("ws_off") == "off"
    assert proxy._readiness_mode("ws_none") == "warn"  # preloaded: no row means no override
    assert w.jobs == []  # nothing to read on these first sightings
    # an expired entry whose refresh is dropped by a full queue keeps its value
    ov.put("ws_rev", "review", at=0.0)
    monkeypatch.setattr(w, "submit", lambda fn: False)
    assert proxy._readiness_mode("ws_rev") == "review"
