"""Telemetry schema rules, Task 9b: a person's own tighten-only settings, GET/PUT /api/telemetry/schema/me.
The principal is the authenticated session's, never the request's; the PUT changes only users[<caller>] of the
workspace profile. Runs on the shared-mode scratch database of test_workspace_scope."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from _dash import remote_client  # noqa: E402
from _scratch_pg import requires_postgres  # noqa: E402
from test_telemetry_rules_api import URL, _call, _profile  # noqa: E402
from test_workspace_scope import ws_world  # noqa: E402,F401

from context_compiler import telemetry_rules as tr  # noqa: E402

ME = URL + "/me"
RUN = "span:cc.run.id"
REQ = "span:cc.request.id"
PSEUDO_DAILY = {"action": "pseudonymize", "params": {"epoch": "daily"}}
REDACT = {"action": "redact"}


def _stored(w, ws=None):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return tr.load(conn, ws or w.ws_fin)


def _counts(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return (conn.execute("SELECT count(*) FROM cc_privacy_audit").fetchone()[0],
                conn.execute("SELECT count(*) FROM cc_audit_log WHERE action = 'telemetry_schema_change'").fetchone()[0])


def _put(w, who, rules, **extra):
    return _call(w, who, "PUT", ME, w.ws_fin, {"rules": rules, **extra})


@requires_postgres
def test_unauthenticated_and_outsiders_are_refused(ws_world):  # noqa: F811
    w = ws_world
    c = remote_client(w.app)
    assert c.get(ME, headers={"X-CC-Workspace": w.ws_fin}).status_code == 401
    assert c.put(ME, headers={"X-CC-Workspace": w.ws_fin}, json={"rules": {}}).status_code == 401
    # a member of another workspace, and a missing workspace header
    assert _call(w, "sup", "GET", ME, w.ws_fin).status_code == 403
    assert _call(w, "sup", "PUT", ME, w.ws_fin, {"rules": {RUN: REDACT}}).status_code == 403
    assert _call(w, "sup", "GET", ME).status_code == 403
    assert _stored(w) is None and _counts(w) == (0, 0)


@requires_postgres
def test_a_viewer_reads_and_saves_only_their_own_rules(ws_world):  # noqa: F811
    w = ws_world
    admin_profile = _profile()
    admin_profile["extra_attributes"] = {"team": "platform"}
    admin_profile["clients"] = {"claude_code": {RUN: PSEUDO_DAILY}}
    admin_profile["users"] = {"someone-else": {REQ: REDACT}}
    assert _call(w, "admin", "PUT", URL, w.ws_fin, admin_profile).status_code == 200
    loaded = _stored(w)
    me = w.users["finadm"].name  # a viewer-role member of ws_fin
    got = _call(w, "finadm", "GET", ME, w.ws_fin)
    assert got.status_code == 200, got.text
    assert got.json()["principal"] == me and got.json()["overrides"] == {}
    r = _put(w, "finadm", {RUN: PSEUDO_DAILY})
    assert r.status_code == 200, r.text
    saved = _stored(w)
    assert r.json()["digest"] == tr.digest(saved)
    assert saved["users"] == {"someone-else": {REQ: REDACT}, me: {RUN: PSEUDO_DAILY}}
    for k in set(saved) | set(loaded):  # every other key of the profile is exactly as loaded
        if k != "users":
            assert saved.get(k) == loaded.get(k), k
    assert _call(w, "finadm", "GET", ME, w.ws_fin).json()["overrides"] == {RUN: PSEUDO_DAILY}


@requires_postgres
def test_no_stored_profile_starts_from_the_standard_preset(ws_world):  # noqa: F811
    w = ws_world
    r = _put(w, "fin", {RUN: PSEUDO_DAILY})
    assert r.status_code == 200, r.text
    saved = _stored(w)
    std = tr.preset("standard")
    assert {k: v for k, v in saved.items() if k != "users"} == {k: v for k, v in std.items() if k != "users"}
    assert saved["users"] == {w.users["fin"].name: {RUN: PSEUDO_DAILY}}


@requires_postgres
def test_a_body_that_names_another_person_changes_nothing(ws_world):  # noqa: F811
    w = ws_world
    assert _call(w, "admin", "PUT", URL, w.ws_fin, _profile()).status_code == 200
    before, counts = _stored(w), _counts(w)
    victim = w.users["fin"].name
    for extra in ({"principal": victim}, {"user": victim}, {"users": {victim: {RUN: REDACT}}},
                  {"fields": {RUN: REDACT}}, {"profile": _profile()}):
        r = _put(w, "finadm", {RUN: REDACT}, **extra)
        assert r.status_code == 400, (extra, r.text)
    # the name inside the rules map is just an unknown field
    r = _call(w, "finadm", "PUT", ME, w.ws_fin, {"rules": {f"user:{victim}": REDACT}})
    assert r.status_code == 400
    assert _call(w, "finadm", "PUT", ME + "/" + victim, w.ws_fin, {"rules": {}}).status_code in (404, 405)
    assert _stored(w) == before and _counts(w) == counts
    # a plain body from finadm only ever writes finadm's key, even when the victim already has rules
    assert _put(w, "fin", {REQ: REDACT}).status_code == 200
    assert _put(w, "finadm", {RUN: REDACT}).status_code == 200
    users = _stored(w)["users"]
    assert users[victim] == {REQ: REDACT} and users[w.users["finadm"].name] == {RUN: REDACT}


@requires_postgres
def test_looser_than_the_workspace_is_refused_and_nothing_is_written(ws_world):  # noqa: F811
    w = ws_world
    p = _profile(**{"span:gen_ai.provider.name": REDACT, RUN: PSEUDO_DAILY})
    assert _call(w, "admin", "PUT", URL, w.ws_fin, p).status_code == 200
    before, counts = _stored(w), _counts(w)
    # the route: an action outside the stricter-or-equal list
    r = _put(w, "finadm", {"span:gen_ai.provider.name": {"action": "pass"}})
    assert r.status_code == 400 and {"field": "span:gen_ai.provider.name", "code": "loosens"} in r.json()["errors"]
    # Rust: the same action with a looser parameter (monthly links more than the workspace's daily)
    r = _put(w, "finadm", {RUN: {"action": "pseudonymize", "params": {"epoch": "monthly"}}})
    assert r.status_code == 400 and any(e["field"] == RUN for e in r.json()["errors"]), r.text
    assert all(set(e) >= {"field", "code"} for e in r.json()["errors"])
    assert _stored(w) == before and _counts(w) == counts


@requires_postgres
def test_content_floor_and_unknown_fields_are_refused(ws_world):  # noqa: F811
    w = ws_world
    assert _call(w, "admin", "PUT", URL, w.ws_fin, _profile()).status_code == 200
    before, counts = _stored(w), _counts(w)
    for rules in ({"span:gen_ai.prompt": {"action": "pass"}},          # content: never leaves
                  {"span:gen_ai.prompt": PSEUDO_DAILY},
                  {"span:enduser.id": PSEUDO_DAILY},                    # restricted and silent in the workspace: a person cannot enable
                  {"span:cc.agent.id": {"action": "pass"}},
                  {"span:no.such.field": REDACT},
                  {RUN: {"action": "nonsense"}},
                  {RUN: "redact"}):
        r = _put(w, "finadm", rules)
        assert r.status_code == 400 and r.json()["errors"], rules
    assert _put(w, "finadm", ["x"]).status_code == 400
    assert _call(w, "finadm", "PUT", ME, w.ws_fin, ["x"]).status_code == 400
    assert _stored(w) == before and _counts(w) == counts


@requires_postgres
def test_two_people_do_not_clobber_each_other_and_the_audit_names_the_caller(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    a, b = w.users["fin"].name, w.users["finadm"].name
    assert _put(w, "fin", {RUN: PSEUDO_DAILY}).status_code == 200
    assert _put(w, "finadm", {REQ: REDACT}).status_code == 200
    assert _stored(w)["users"] == {a: {RUN: PSEUDO_DAILY}, b: {REQ: REDACT}}
    assert _put(w, "fin", {}).status_code == 200  # an empty map clears one's own rules only
    assert _stored(w)["users"] == {b: {REQ: REDACT}}
    with psycopg.connect(w.dsn) as conn:
        actors = [r[0] for r in conn.execute("SELECT actor FROM cc_privacy_audit WHERE workspace_id = %s ORDER BY id", (w.ws_fin,))]
        dash = [r[0] for r in conn.execute("SELECT actor FROM cc_audit_log WHERE action = 'telemetry_schema_change' ORDER BY id")]
    assert actors == [a, b, a] and dash == [a, b, a]
    # an unchanged save writes no audit row
    assert _put(w, "finadm", {REQ: REDACT}).status_code == 200
    assert _counts(w)[0] == 3


@requires_postgres
def test_get_offers_only_stricter_or_equal_actions_and_a_preview_for_the_callers_scope(ws_world):  # noqa: F811
    w = ws_world
    p = _profile(**{"span:gen_ai.provider.name": REDACT, REQ: PSEUDO_DAILY})
    assert _call(w, "admin", "PUT", URL, w.ws_fin, p).status_code == 200
    me = w.users["finadm"].name
    assert _put(w, "finadm", {RUN: REDACT}).status_code == 200
    d = _call(w, "finadm", "GET", ME, w.ws_fin).json()
    rows = {f["key"]: f for f in d["fields"]}
    assert rows["span:gen_ai.provider.name"]["allowed"] == ["redact"] and rows["span:gen_ai.provider.name"]["source"] == "workspace"
    assert rows[REQ]["workspace_rule"] == PSEUDO_DAILY and rows[REQ]["allowed"][-1] == "pseudonymize"
    assert rows["span:gen_ai.prompt"]["allowed"] == ["redact"] and rows["span:enduser.id"]["allowed"] == ["redact"]
    opts = {f["key"]: f for f in tr.options()["fields"]}
    assert d["params"] == {k: tr.options()[k] for k in ("epochs", "time_buckets", "max_mask_keep")}  # a viewer cannot read /options
    assert "public_key" not in json.dumps(d["recipients"]) and rows[RUN]["default"] == opts[RUN]["default"]
    for k, row in rows.items():
        assert row["allowed"] and row["allowed"] == opts[k]["allowed"][: len(row["allowed"])]  # a prefix of the Rust list
    # the preview is the Rust answer for the stored profile, this person, this installation floor
    stored = _stored(w)
    for signal, got in d["preview"].items():
        sample = {**tr.synthetic_sample(tr.options(), signal), "workspace": w.ws_fin, "user": me}
        sample.update({k: v for k, v in tr.installation_floor(str(sample.get("level") or "info")).items() if k != "level"})
        assert got == tr.preview(stored, sample), signal
    assert "cc.run.id" not in d["preview"]["span"]["exported"]  # the person's own redact applies to their export


@requires_postgres
def test_limits_on_rule_count_and_body_size(ws_world):  # noqa: F811
    w = ws_world
    many = {f"x{i}": REDACT for i in range(65)}
    assert _put(w, "finadm", many).status_code == 400
    r = _call(w, "finadm", "PUT", ME, w.ws_fin, {"rules": {RUN: {"action": "redact", "params": {"pad": "x" * 70_000}}}})
    assert r.status_code in (400, 413)
    assert _stored(w) is None and _counts(w) == (0, 0)


def test_with_user_rules_touches_only_the_callers_key():
    p = _profile()
    p["users"] = {"bob": {REQ: REDACT}}
    new = tr.with_user_rules(p, "alice", {RUN: REDACT})
    assert new["users"] == {"bob": {REQ: REDACT}, "alice": {RUN: REDACT}} and p["users"] == {"bob": {REQ: REDACT}}
    assert tr.with_user_rules(new, "alice", {})["users"] == {"bob": {REQ: REDACT}}
    assert json.dumps({k: v for k, v in new.items() if k != "users"}) == json.dumps({k: v for k, v in p.items() if k != "users"})


# ── fix round 1: only a person the proxy can attribute requests to ──

def test_attribution_refusal_cases():
    ok = {"status": "active", "kind": "user"}
    assert tr.attribution_refusal("alice", True, ok) is None
    for sub in ("local", "api-key", "push-token", ""):
        assert tr.attribution_refusal(sub, True, ok) == tr.NOT_ATTRIBUTABLE
    assert tr.attribution_refusal("alice", False, ok) == tr.NOT_ATTRIBUTABLE      # single-user install
    assert tr.attribution_refusal("ghost", True, None) == tr.NOT_ATTRIBUTABLE      # unknown principal
    assert tr.attribution_refusal("g", True, {"status": "active", "kind": "group"}) == tr.NOT_ATTRIBUTABLE
    assert tr.attribution_refusal("x", True, {"status": "disabled", "kind": "user"}) == tr.NOT_ATTRIBUTABLE
    assert "your own proxy token" in tr.NOT_ATTRIBUTABLE


@requires_postgres
def test_single_user_mode_and_unknown_principals_are_refused_and_write_nothing(ws_world, monkeypatch):  # noqa: F811
    from context_compiler import workspace_store as wst
    w = ws_world
    assert _put(w, "finadm", {RUN: REDACT}).status_code == 200
    before, counts = _stored(w), _counts(w)
    # unknown principal in shared mode: scope resolution already treats it as a non-member (403); the handler's own
    # check (unit test above) is the second line. Either way: refused, nothing written.
    real = wst.principal_facts
    monkeypatch.setattr(wst, "principal_facts", lambda conn, sub: None if sub == w.users["fin"].name else real(conn, sub))
    for method, body in (("GET", None), ("PUT", {"rules": {REQ: REDACT}})):
        assert _call(w, "fin", method, ME, w.ws_fin, body).status_code in (403, 409), method
    monkeypatch.setattr(wst, "principal_facts", real)
    # single-user install: nobody is attributable
    monkeypatch.setattr(w.app.state, "install_mode", "local")
    for method, body in (("GET", None), ("PUT", {"rules": {REQ: REDACT}})):
        r = _call(w, "finadm", method, ME, w.ws_fin, body)
        assert r.status_code == 409 and r.json()["code"] == "not_attributable", (method, r.text)
        assert "your own proxy token" in r.json()["reason"]
    assert _stored(w) == before and _counts(w) == counts


@requires_postgres
def test_an_attributable_user_still_works_and_gets_the_matched_principal(ws_world):  # noqa: F811
    w = ws_world
    d = _call(w, "finadm", "GET", ME, w.ws_fin)
    assert d.status_code == 200 and d.json()["principal"] == w.users["finadm"].name and d.json()["attributable"] is True
