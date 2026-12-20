"""Telemetry schema rules, Task 8: the OTel export path under a stored profile (pseudonymised preset, floor never
loosened, refresh without restart, a failed read keeps the previous profile) and the routes GET/PUT
/api/telemetry/schema, GET .../options, POST .../preview (admin only, 400 with {field, code}, options = the Rust list).
The route tests run on the shared-mode scratch database of test_workspace_scope."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres
from telemetry_samples import KEY, SAMPLE_DECISIONS, sample_trace

from context_compiler import telemetry_rules as tr
from context_compiler.telemetry_guard import ExportGuard

RID = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CONV = "c0ffee00c0ffee00"
WS = "ws_default"


def _profile(**fields_override) -> dict:
    """The Pseudonymised preset's id rules (monthly) for the spans, logs and metric of a request, plus the redacted
    client label. (The preset's expansion lives in Rust; this is the same content written out.)"""
    fields = {}
    for f in tr.options()["fields"]:
        if f["name"] in ("cc.run.id", "cc.request.id", "gen_ai.conversation.id") and "pseudonymize" in f["allowed"]:
            fields[f"{f['signal']}:{f['name']}"] = {"action": "pseudonymize", "params": {"epoch": "monthly"}}
    fields.update(fields_override)
    return {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": "pseudonymised_controlled",
            "preset": "pseudonymised", "fields": fields}


# ── the OTel path ──

otel_mod = pytest.importorskip("opentelemetry.sdk")


def _exporter(source=None, env=None, level="debug", clock=None):
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    try:
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter as Logs
    except ImportError:  # pragma: no cover
        from opentelemetry.sdk._logs.export import InMemoryLogExporter as Logs
    from context_compiler.otel import OtelExporter
    from context_compiler.otel_config import load_settings
    spans, logs = InMemorySpanExporter(), Logs()
    exp = OtelExporter(load_settings({"enabled": True, "level": level}, {}), span_exporter=spans,
                       metric_reader=InMemoryMetricReader(), log_exporter=logs, key=KEY, env=env or {},
                       profile_source=source, profile_interval_s=0.0)
    return exp, spans, logs


def _record(exp, conversation=CONV):
    t = sample_trace()
    t.link(conversation_id=conversation)
    exp.record(t, t.rows(), t.usage_row, list(SAMPLE_DECISIONS))
    assert exp.force_flush(5.0)


def _chat(spans) -> list:
    return [s for s in spans.get_finished_spans() if s.name.startswith("chat")]


def _id_values(spans, logs) -> dict:
    out = {"span": [], "log": []}
    for s in _chat(spans):
        out["span"].append({k: s.attributes.get(k) for k in ("cc.run.id", "cc.request.id", "gen_ai.conversation.id")})
    for ld in logs.get_finished_logs():
        out["log"].append({k: ld.log_record.attributes.get(k) for k in ("cc.run.id", "cc.request.id")})
    return out


def test_no_profile_is_todays_export():
    """No source, and a source with nothing stored, export exactly as before (a pseudonym from the install key)."""
    exp0, s0, l0 = _exporter(None)
    exp1, s1, l1 = _exporter(lambda: {})
    for e in (exp0, exp1):
        _record(e)
    a, b = _id_values(s0, l0), _id_values(s1, l1)
    assert a["span"][0]["cc.run.id"] == b["span"][0]["cc.run.id"] and a["span"][0]["cc.run.id"] == ExportGuard("debug", KEY).pseudonym(RID)


def test_pseudonymised_preset_exports_no_clear_id_and_a_session_still_correlates():
    exp, spans, logs = _exporter(lambda: {WS: _profile()})
    _record(exp)
    _record(exp)
    _record(exp, conversation="deadbeefdeadbeef")
    blob = json.dumps([dict(s.attributes) for s in spans.get_finished_spans()]
                      + [dict(ld.log_record.attributes) for ld in logs.get_finished_logs()], default=str)
    assert RID not in blob and CONV not in blob and "deadbeefdeadbeef" not in blob
    ids = _id_values(spans, logs)["span"]
    run = [i["cc.run.id"] for i in ids]
    conv = [i["gen_ai.conversation.id"] for i in ids]
    assert all(r and len(r) == 16 for r in run) and len(set(run)) == 1  # the same session correlates
    assert conv[0] == conv[1] != conv[2]
    # the rule, not the install-key pseudonym, produced it
    assert run[0] != ExportGuard("debug", KEY).pseudonym(RID)


def test_the_profile_is_picked_up_without_a_restart_and_a_failed_read_keeps_it():
    state = {"profiles": {}, "fail": False, "reads": 0}

    def source():
        state["reads"] += 1
        if state["fail"]:
            raise RuntimeError("db down")
        return state["profiles"]
    exp, spans, logs = _exporter(source)
    _record(exp)
    legacy = _id_values(spans, logs)["span"][-1]["cc.run.id"]
    state["profiles"] = {WS: _profile()}
    _record(exp)  # interval 0: the next record reads it
    ruled = _id_values(spans, logs)["span"][-1]["cc.run.id"]
    assert ruled != legacy
    state["fail"] = True
    _record(exp)
    state["fail"] = False
    _record(exp)
    state["profiles"] = {}  # a successful read without the row removes the profile (back to today's pseudonym)
    _record(exp)
    got = [i["cc.run.id"] for i in _id_values(spans, logs)["span"][1:]]
    assert got == [ruled] * 3 + [legacy]
    assert state["reads"] >= 4


def test_refresh_is_throttled_by_its_interval():
    clock = [100.0]
    calls = []

    class G:
        def set_profile(self, ws, p, f):
            calls.append(ws)
            return "[]"
    reads = []
    sync = tr.ProfileSync(G(), lambda: reads.append(1) or {WS: _profile()}, {"level": "info", "works_council": False,
                                                                             "disabled": False}, 15.0, lambda: clock[0])
    assert sync.refresh() and calls == [WS]
    assert not sync.refresh() and len(reads) == 1  # inside the interval: no read
    clock[0] += 16
    assert not sync.refresh() and len(reads) == 2 and calls == [WS]  # read again, digest unchanged: not reinstalled


@pytest.mark.parametrize("env,enabled", [({"CC_WORKFORCE_PROFILE": "works_council"}, True), ({}, False),
                                         ({"OTEL_SDK_DISABLED": "true"}, True)])
def test_a_stored_profile_never_loosens_the_installation_floor(env, enabled):
    floor = tr.installation_floor("debug", enabled, env)
    assert floor["works_council"] or floor["disabled"]
    g = ExportGuard("debug", KEY)
    # a profile that would export an end-user id and the run id under the standard floor
    p = _profile(**{"span:enduser.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}}})
    assert tr.ProfileSync(g, lambda: {WS: p}, floor).refresh(force=True)
    assert g.filter_for("span", {"enduser.id": "alice", "cc.run.id": RID}, WS, None, None, 1_794_000_000_000) == {}
    open_floor = ExportGuard("debug", KEY)
    tr.ProfileSync(open_floor, lambda: {WS: p}, tr.installation_floor("debug", True, {})).refresh(force=True)
    assert "enduser.id" in open_floor.filter_for("span", {"enduser.id": "alice"}, WS, None, None, 1_794_000_000_000)


def test_the_exporter_builds_the_floor_from_the_workforce_setting():
    exp, spans, logs = _exporter(lambda: {WS: _profile()}, env={"CC_WORKFORCE_PROFILE": "works_council"})
    _record(exp)
    assert _id_values(spans, logs)["span"][0]["cc.run.id"] is None  # nothing leaves a works-council host


def test_a_user_and_client_reach_the_guard():
    """The request's principal and client label are the scope (a user rule narrows only that principal)."""
    p = _profile(**{})
    p["users"] = {"alice": {"span:cc.run.id": {"action": "redact"}}}
    exp, spans, logs = _exporter(lambda: {WS: p})
    t = sample_trace()
    t.identity = {"workspace": WS, "principal": "alice"}
    exp.record(t, t.rows(), t.usage_row, [])
    t2 = sample_trace()
    t2.identity = {"workspace": WS, "principal": "bob"}
    exp.record(t2, t2.rows(), t2.usage_row, [])
    assert exp.force_flush(5.0)
    a, b = sorted(_chat(spans), key=lambda s: s.attributes.get("cc.run.id") is not None)
    assert a.attributes.get("cc.run.id") is None and b.attributes.get("cc.run.id")


def test_pseudonyms_change_flag():
    old, new = _profile(), _profile()
    assert tr.pseudonyms_change(None, new) and not tr.pseudonyms_change(old, new)
    k = next(iter(new["fields"]))
    new["fields"][k] = {"action": "pseudonymize", "params": {"epoch": "daily"}}
    assert tr.pseudonyms_change(old, new)


# ── the routes ──

pytest.importorskip("fastapi")
from _dash import auth, remote_client  # noqa: E402
from test_workspace_scope import ws_world  # noqa: E402,F401

URL = "/api/telemetry/schema"


def _call(w, who, method, path, ws=None, body=None):
    h = {**auth(w.users[who].token)}
    if ws:
        h["X-CC-Workspace"] = ws
    return remote_client(w.app).request(method, path, headers=h, json=body)


@requires_postgres
def test_non_admin_cannot_read_or_write_and_nothing_is_stored(ws_world):  # noqa: F811
    w = ws_world
    for who in ("fin", "sup", "finadm"):  # operator, viewer, workspace admin with the viewer role
        assert _call(w, who, "PUT", URL, w.ws_fin, _profile()).status_code == 403, who
        assert _call(w, who, "GET", URL, w.ws_fin).status_code == 403, who
        assert _call(w, who, "GET", URL + "/options", w.ws_fin).status_code == 403, who
        assert _call(w, who, "POST", URL + "/preview", w.ws_fin, {"profile": _profile(), "sample": {}}).status_code == 403
    got = _call(w, "admin", "GET", URL, w.ws_fin)
    assert got.status_code == 200 and got.json()["profile"] is None


@requires_postgres
def test_invalid_put_is_400_with_fields_and_writes_nothing(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    bad = _profile(**{"span:no.such.field": {"action": "redact"}})
    r = _call(w, "admin", "PUT", URL, w.ws_fin, bad)
    assert r.status_code == 400, r.text
    errs = r.json()["errors"]
    assert errs and all(set(e) == {"field", "code"} for e in errs) and "no.such.field" in json.dumps(errs)
    assert _call(w, "admin", "PUT", URL, w.ws_fin, ["x"]).status_code == 400
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT count(*) FROM cc_workspace_settings WHERE settings ? 'telemetry_schema'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM cc_privacy_audit").fetchone()[0] == 0
    assert _call(w, "admin", "GET", URL, w.ws_fin).json()["profile"] is None


@requires_postgres
def test_admin_saves_reads_and_the_exporter_picks_it_up(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    p = _profile()
    r = _call(w, "admin", "PUT", URL, w.ws_fin, p)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["digest"] == tr.digest(p) and d["pseudonyms_change"] is True
    assert _call(w, "admin", "PUT", URL, w.ws_fin, p).json()["pseudonyms_change"] is False
    got = _call(w, "admin", "GET", URL, w.ws_fin).json()
    assert got["profile"] == p and got["digest"] == d["digest"] and "pseudonymised" in got["presets"]
    # another workspace sees none
    assert _call(w, "admin", "GET", URL, w.ws_sup).json()["profile"] is None
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT count(*) FROM cc_privacy_audit WHERE workspace_id = %s", (w.ws_fin,)).fetchone()[0] == 1
        stored = tr.load_all(conn)
    assert stored == {w.ws_fin: p}
    # the refresh the exporter runs reads the same rows
    exp, spans, logs = _exporter(lambda: tr.load_all(psycopg.connect(w.dsn)))
    t = sample_trace()
    t.identity = {"workspace": w.ws_fin, "principal": "fin"}
    exp.record(t, t.rows(), t.usage_row, [])
    assert exp.force_flush(5.0)
    (s,) = _chat(spans)
    assert s.attributes["cc.run.id"] != ExportGuard("debug", KEY).pseudonym(RID) and RID not in json.dumps(dict(s.attributes))


@requires_postgres
def test_options_equal_the_rust_list_and_preview_is_the_rust_answer(ws_world):  # noqa: F811
    from context_compiler import _core
    from context_compiler.telemetry_catalog import FACTS_JSON
    w = ws_world
    r = _call(w, "admin", "GET", URL + "/options", w.ws_fin)
    got = r.json()
    pages = got.pop("aggregate_blocked_pages", None)  # the route adds the pages an aggregate-only workspace blocks
    assert r.status_code == 200 and got == json.loads(_core.telemetry_rules_options(FACTS_JSON))
    assert isinstance(pages, list) and all(isinstance(x, str) for x in pages)
    sample = {"signal": "span", "attrs": {"cc.run.id": RID}}
    p = _profile()
    r = _call(w, "admin", "POST", URL + "/preview", w.ws_fin, {"profile": p, "sample": sample})
    assert r.status_code == 200, r.text
    assert RID not in json.dumps(r.json()) and r.json()["exported"]["cc.run.id"]
    bad = _call(w, "admin", "POST", URL + "/preview", w.ws_fin, {"profile": "x", "sample": sample})
    assert bad.status_code == 400


@requires_postgres
def test_preset_route_returns_the_rust_expansion_for_admins_only(ws_world):  # noqa: F811
    w = ws_world
    r = _call(w, "admin", "GET", URL + "/preset/pseudonymised", w.ws_fin)
    assert r.status_code == 200 and r.json() == tr.preset("pseudonymised") and r.json()["mode"] == "pseudonymised_controlled"
    assert tr.validate(r.json()) == []
    assert _call(w, "admin", "GET", URL + "/preset/nope", w.ws_fin).status_code == 404
    assert _call(w, "sup", "GET", URL + "/preset/strict", w.ws_fin).status_code == 403


# ── fix round 1: observable, fail closed, deletable ──

FLOOR = {"level": "debug", "works_council": False, "disabled": False}
AT = 1_794_000_000_000


def _ids(g, ws=WS):
    return g.filter_for("span", {"cc.run.id": RID, "enduser.id": "alice"}, ws, None, None, AT)


def test_a_stored_row_that_cannot_install_gets_strict_until_a_good_load_and_status_says_so():
    g = ExportGuard("debug", KEY)
    state = {"p": {WS: {"version": 99, "bogus": True}}}
    sync = tr.ProfileSync(g, lambda: state["p"], FLOOR, 0.0)
    assert sync.refresh(force=True)
    assert _ids(g) == {}  # strict: every identifier redacted (the baseline would have exported a pseudonym)
    st = sync.status()
    assert st["profiles_loaded"] == 0 and st["profiles"] == {WS: "strict-fallback"}
    assert st["profile_failures"] == 1 and st["profile_last_error"] == "InvalidProfile"
    assert "bogus" not in json.dumps(st)
    sync.refresh(force=True)  # the same bad row is not retried or recounted
    assert sync.status()["profile_failures"] == 1
    good = _profile(**{"span:enduser.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}}})
    state["p"] = {WS: good}
    assert sync.refresh(force=True)
    st = sync.status()
    assert st["profiles_loaded"] == 1 and st["profiles"] == {WS: tr.digest(good)} and st["profile_last_error"] is None
    assert _ids(g).get("enduser.id")


def test_an_unreadable_database_before_any_profile_keeps_the_baseline_and_reports():
    g = ExportGuard("debug", KEY)

    def boom():
        raise ConnectionError("password=hunter2")
    sync = tr.ProfileSync(g, boom, FLOOR, 0.0)
    assert not sync.refresh(force=True)
    st = sync.status()
    assert st["profiles_loaded"] == 0 and st["profile_failures"] == 1 and st["profile_last_error"] == "ConnectionError"
    assert "hunter2" not in json.dumps(st)
    assert _ids(g) == ExportGuard("debug", KEY).filter("span", {"cc.run.id": RID, "enduser.id": "alice"})


def test_a_deleted_row_clears_the_profile_but_a_failed_read_does_not():
    g = ExportGuard("debug", KEY)
    state = {"p": {WS: _profile(), "ws_b": _profile()}, "fail": False}

    def src():
        if state["fail"]:
            raise RuntimeError("x")
        return state["p"]
    sync = tr.ProfileSync(g, src, FLOOR, 0.0)
    sync.refresh(force=True)
    ruled = _ids(g)
    assert ruled != ExportGuard("debug", KEY).filter("span", {"cc.run.id": RID, "enduser.id": "alice"})
    state["fail"] = True
    state["p"] = {}
    sync.refresh(force=True)
    assert _ids(g) == ruled and sync.status()["profiles_loaded"] == 2  # failed read: untouched
    state["fail"] = False
    assert sync.refresh(force=True)  # successful read without the rows
    assert _ids(g) == ExportGuard("debug", KEY).filter("span", {"cc.run.id": RID, "enduser.id": "alice"})
    assert sync.status()["profiles_loaded"] == 0 and sync.status()["profiles"] == {}


def test_exporter_status_carries_the_profile_flags():
    exp, _s, _l = _exporter(lambda: {WS: _profile()})
    st = exp.status()
    assert st["profiles_loaded"] == 1 and st["profile_failures"] == 0 and st["profile_last_error"] is None
    from context_compiler.otel_config import PROXY_STATUS_KEYS
    assert {"profiles_loaded", "profiles", "profile_failures", "profile_last_error"} <= set(PROXY_STATUS_KEYS)


@requires_postgres
def test_audit_follows_the_save_and_a_failing_save_is_a_clean_503(ws_world, monkeypatch):  # noqa: F811
    from context_compiler.dashboard import server
    w = ws_world
    order = []
    real = tr.save
    monkeypatch.setattr(tr, "save", lambda *a, **k: (order.append("save"), real(*a, **k))[1])
    r = _call(w, "admin", "PUT", URL, w.ws_fin, _profile())
    assert r.status_code == 200, r.text
    import psycopg
    with psycopg.connect(w.dsn) as conn:  # the dashboard audit row exists, written after the save ran
        n = conn.execute("SELECT count(*) FROM cc_audit_log WHERE action = 'telemetry_schema_change'").fetchone()[0]
    assert order == ["save"] and n == 1

    def explode(*a, **k):
        raise RuntimeError("secret value 1234")
    monkeypatch.setattr(tr, "save", explode)
    r = _call(w, "admin", "PUT", URL, w.ws_fin, _profile(**{"span:cc.run.id": {"action": "redact"}}))
    assert r.status_code == 503 and "1234" not in r.text
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT count(*) FROM cc_audit_log WHERE action = 'telemetry_schema_change'").fetchone()[0] == 1


# ── fix round 2: malformed stored values, strict failure, firing scope ──

@pytest.mark.parametrize("bad", [None, [], ["x"], "text", 7])
def test_a_stored_non_object_value_is_strict_counted_once_then_replaced(bad):
    g = ExportGuard("debug", KEY)
    state = {"p": {WS: bad}}
    sync = tr.ProfileSync(g, lambda: state["p"], FLOOR, 0.0)
    assert sync.refresh(force=True)
    assert _ids(g) == {} and sync.status()["profiles"] == {WS: "strict-fallback"}
    assert sync.status()["profile_failures"] == 1 and sync.status()["profile_last_error"] == "InvalidProfile"
    sync.refresh(force=True)
    sync.refresh(force=True)
    assert sync.status()["profile_failures"] == 1  # not recounted
    state["p"] = {WS: _profile()}
    assert sync.refresh(force=True)
    assert sync.status()["profiles"] == {WS: tr.digest(_profile())} and sync.status()["profile_last_error"] is None
    assert _ids(g)  # the good profile, not strict ... and then an ABSENT row clears to the baseline:
    state["p"] = {}
    assert sync.refresh(force=True)
    assert _ids(g) == ExportGuard("debug", KEY).filter("span", {"cc.run.id": RID, "enduser.id": "alice"})


def test_a_failed_read_touches_nothing_even_with_a_malformed_row_installed():
    g = ExportGuard("debug", KEY)
    state = {"p": {WS: None}, "fail": False}

    def src():
        if state["fail"]:
            raise OSError("x")
        return state["p"]
    sync = tr.ProfileSync(g, src, FLOOR, 0.0)
    sync.refresh(force=True)
    state["fail"], state["p"] = True, {}
    sync.refresh(force=True)
    assert _ids(g) == {} and sync.status()["profiles"] == {WS: "strict-fallback"}


@requires_postgres
def test_load_all_returns_malformed_values_not_skips_them():
    import psycopg
    from _scratch_pg import scratch_dsn
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_trl") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        for ws, v in (("a", "null"), ("b", "[1]"), ("c", '"s"'), ("d", "5"), ("e", '{"version": 1}')):
            c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s, jsonb_build_object('telemetry_schema', %s::jsonb))", (ws, v))
        c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('f', '{}')")  # absent key
        got = tr.load_all(c)
    assert got == {"a": None, "b": [1], "c": "s", "d": 5, "e": {"version": 1}}


def test_a_strict_fallback_that_cannot_install_is_reported_and_not_claimed():
    class G:
        def set_profile(self, ws, p, f):
            return json.dumps([{"field": None, "code": "refused"}])

        def clear_profile(self, ws):
            pass
    sync = tr.ProfileSync(G(), lambda: {WS: None}, FLOOR, 0.0)
    sync.refresh(force=True)
    st = sync.status()
    assert st["profiles"] == {} and st["profile_last_error"] == "strict_failed" and st["profile_failures"] >= 2


def test_firing_context_workspace_and_principal_reach_the_record():
    """The proxy's firing ctx names workspace_id / principal_id: a per-user rule redacts that user's firing ids."""
    p = _profile()
    p["users"] = {"alice": {"log_attr:cc.run.id": {"action": "redact"}}}
    exp, spans, logs = _exporter(lambda: {"ws_x": p})
    firing = {"rule_id": "r1", "trigger": "request", "mode": "block", "outcome": "blocked",
              "actions": [{"action": "block"}], "action_outcomes": ["done"]}

    def run_ids(principal):
        before = len(logs.get_finished_logs())
        exp.record_firings([firing], {"run_id": RID, "request_id": "r-1", "workspace_id": "ws_x", "principal_id": principal})
        assert exp.force_flush(5.0)
        return [ld.log_record.attributes.get("cc.run.id") for ld in logs.get_finished_logs()[before:]]
    alice, bob = run_ids("alice"), run_ids("bob")
    assert alice and all(v is None for v in alice)
    assert bob and all(v and v != RID for v in bob)
