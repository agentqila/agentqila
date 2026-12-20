"""Prompt registry reference mode and secret scan (Confident AI parity Task 8b) on a scratch Postgres database.

Reference mode: the registry stores metadata only (hash, variables, labels, an optional source ref); resolve answers
metadata and never text; the gateway refuses to inject (409 `prompt_reference_mode`) and records the version a
request used through `X-AQ-Prompt-Used: name:vN`. Secret scan: an inline save (template, params) and every name the
owner types (label, ref_label) is scanned with the guard's detector; a finding is 422 `secret_in_prompt` with kinds
and line numbers only, nothing stored, unless `CC_PROMPT_SECRET_SCAN_OVERRIDE` is on (audited, kinds only)."""
from __future__ import annotations

import base64
import json
import logging
import threading

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import prompt_gateway as pg  # noqa: E402
from context_compiler import prompt_registry as pr  # noqa: E402
from test_prompt_registry_pg import _call, _q, _sql, w  # noqa: E402,F401

# Fake keys assembled at run time so this source holds no key-shaped literal.
AWS = "AK" + "IAQWERTYUIOPASDFGH"
GH = "gh" + "p_" + "0123456789abcdefghijklmnopqrstuvwxyz"
TEXT = "ZZ-REFERENCE-TEXT-ZZ Hi {{name}}"


def _create(w, name="ref", mode="reference"):
    r = _call(w, "admin", "POST", "/api/prompts", {"name": name, "namespace_id": w.pay, "mode": mode})
    assert r.status_code == 200, r.text
    return r.json()["prompt_id"]


def _report(w, name="ref", base=0, who="admin", **body):
    h = pr.content_hash(TEXT)
    payload = {"content_hash": h["content_hash"], "variables": h["variables"], "base": base, **body}
    return _call(w, who, "POST", f"/api/prompts/{name}/versions?{_q(w)}", payload)


def _no_secret_anywhere(w, caplog, *values):
    dump = json.dumps(_sql(w, "SELECT detail, resource_id, action FROM cc_audit_log"))
    dump += json.dumps(_sql(w, "SELECT state::text FROM cc_prompt_state"))
    dump += json.dumps(_sql(w, "SELECT event::text FROM cc_prompt_events"))
    server_logs = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("httpx"))  # not the test client's own URL log
    for v in values:
        assert v not in dump and v not in server_logs and all(v not in t for t in w.seen), v


# ---------------------------------------------------------------- reference mode

def test_reference_mode_stores_only_metadata_and_never_returns_text(w):
    pid = _create(w)
    r = _report(w, ref_label="git:v1.0")
    assert r.status_code == 200, r.text
    assert r.json()["version_id"] == pr.content_hash(TEXT)["content_hash"]
    (state,) = _sql(w, "SELECT state FROM cc_prompt_state WHERE asset_id = %s", (pid,))[0]
    assert state["mode"] == "reference" and "template" not in state["versions"][0]
    assert "ZZ-REFERENCE-TEXT-ZZ" not in json.dumps(state)
    # text is refused in reference mode, nothing stored
    r = _call(w, "admin", "POST", f"/api/prompts/ref/versions?{_q(w)}", {"template": TEXT, "base": 1})
    assert (r.status_code, r.json()["error"]) == (400, "text_in_reference_mode")
    detail = _call(w, "admin", "GET", f"/api/prompts/ref?{_q(w)}").json()
    assert detail["mode"] == "reference" and detail["versions"][0]["ref_label"] == "git:v1.0"
    listed = _call(w, "admin", "GET", f"/api/prompts?{_q(w)}").json()["prompts"]
    assert [p["mode"] for p in listed] == ["reference"]


def test_reference_resolve_and_render_return_metadata_only(w):
    pid = _create(w)
    assert _report(w).status_code == 200
    h = pr.content_hash(TEXT)
    for q in ("", "&version=1"):
        r = _call(w, "alice", "GET", f"/api/prompts/ref/resolve?{_q(w)}{q}")
        assert r.status_code == 200, r.text
        out = r.json()
        assert set(out) == {"prompt_id", "version", "label", "mode", "content_hash", "variables", "ref_label",
                            "version_id"}
        assert (out["prompt_id"], out["mode"], out["content_hash"], out["variables"]) == (
            pid, "reference", h["content_hash"], ["name"])


def test_inline_reference_fields_and_mode_changes_are_refused(w):
    _create(w, "inl", mode="inline")
    r = _call(w, "admin", "POST", f"/api/prompts/inl/versions?{_q(w)}",
              {"content_hash": "a" * 64, "variables": [], "base": 0})
    assert (r.status_code, r.json()["error"]) == (400, "not_reference_mode")
    r = _call(w, "admin", "POST", "/api/prompts", {"name": "x", "namespace_id": w.pay, "mode": "hosted"})
    assert r.status_code == 400
    # no route takes a mode after creation
    r = _call(w, "admin", "POST", f"/api/prompts/inl/versions?{_q(w)}", {"template": "a", "base": 0, "mode": "reference"})
    assert r.status_code == 400 and r.json()["error"] == "unknown field"


@pytest.mark.parametrize("bad, code", [("A" * 64, "invalid_hash"), ("a" * 63, "invalid_hash"), ("x" * 64, "invalid_hash")])
def test_malformed_hashes_are_refused(w, bad, code):
    _create(w)
    r = _call(w, "admin", "POST", f"/api/prompts/ref/versions?{_q(w)}", {"content_hash": bad, "variables": [], "base": 0})
    assert (r.status_code, r.json()["error"]) == (400, code)


def test_duplicate_conflict_and_concurrent_reports(w):
    _create(w)
    assert _report(w).status_code == 200
    again = _report(w, base=1)
    assert again.status_code == 200 and again.json()["created"] is False
    h = pr.content_hash(TEXT)["content_hash"]
    r = _call(w, "admin", "POST", f"/api/prompts/ref/versions?{_q(w)}", {"content_hash": h, "variables": ["other"], "base": 1})
    assert (r.status_code, r.json()["error"]) == (400, "hash_conflict")
    results = []

    def one(i):
        results.append(_call(w, "admin", "POST", f"/api/prompts/ref/versions?{_q(w)}",
                             {"content_hash": f"{i:x}" * 64, "variables": [], "base": 1}).status_code)
    ts = [threading.Thread(target=one, args=(i,)) for i in (11, 12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(results) == [200, 409]


def test_reference_rbac_and_cross_namespace(w):
    _create(w)
    assert _report(w, who="bob").status_code == 403   # browse only
    assert _report(w, who="carol").status_code == 404  # sees nothing
    r = _call(w, "eve", "POST", f"/api/prompts/ref/versions?{_q(w)}", {"content_hash": "a" * 64, "variables": [], "base": 0},
              workspace=w.ws2)
    assert r.status_code == 404
    r = _call(w, "admin", "POST", f"/api/prompts/ref/versions?{_q(w, w.misc)}", {"content_hash": "a" * 64, "variables": [], "base": 0})
    assert r.status_code == 404


# ---------------------------------------------------------------- secret scan

def _save(w, template, name="inl", base=0, **kw):
    return _call(w, "admin", "POST", f"/api/prompts/{name}/versions?{_q(w)}", {"template": template, "base": base, **kw})


@pytest.mark.parametrize("make, kind, line", [
    (lambda: f"You help.\nUse {AWS} for S3.", "aws_key", 2),
    (lambda: "line\n" + "ＡＫＩＡ" + AWS[4:], "aws_key", 2),
    (lambda: f"a​{GH[:3]}​{GH[3:]}", "github_token", 1),
    (lambda: f"intro\ntoken {GH[:12]}\n{GH[12:]}", "github_token", 2),
    (lambda: "blob " + base64.b64encode(f"k={AWS}".encode()).decode(), "aws_key", 1),
])
def test_secret_in_prompt_blocked_in_hosted_mode(w, caplog, make, kind, line):
    caplog.set_level(logging.DEBUG)
    pid = _create(w, "inl", mode="inline")
    text = make()
    r = _save(w, text)
    assert r.status_code == 422, r.text
    out = r.json()
    assert out["error"] == "secret_in_prompt" and out["count"] >= 1
    assert {"kind": kind, "line": line, "where": "template"} in [
        {k: f[k] for k in ("kind", "line", "where")} for f in out["findings"]]
    (state,) = _sql(w, "SELECT state FROM cc_prompt_state WHERE asset_id = %s", (pid,))[0]
    assert not state.get("versions")
    _no_secret_anywhere(w, caplog, AWS, GH, AWS[4:], GH[12:])


def test_secrets_in_params_labels_and_ref_labels_are_blocked(w, caplog):
    caplog.set_level(logging.DEBUG)
    _create(w, "inl", mode="inline")
    r = _save(w, "Hi {{x}}", params={"metadata_schema": {"x": {"default": f"line one\nuse {AWS}"}}})
    f = r.json()["findings"][0]
    assert (r.status_code, f["where"], f["field"], f["line"]) == (422, "params", "metadata_schema.x.default", 2)
    r = _save(w, "Hi {{x}}", params={"metadata_schema": {AWS: {"type": "string"}}})
    assert r.status_code == 422 and r.json()["findings"][0]["field"] == "metadata_schema.[secret]"
    assert _save(w, "Hi {{x}}").status_code == 200
    key_label = "sk-" + "abcdefghij0123456789ab"
    r = _call(w, "admin", "PUT", f"/api/prompts/inl/labels/{key_label}?{_q(w)}", {"version": 1, "base": 0})
    assert (r.status_code, r.json()["error"], r.json()["findings"][0]["where"]) == (422, "secret_in_prompt", "label")
    r = _call(w, "admin", "POST", f"/api/prompts/inl/rollback?{_q(w)}&label={key_label}", {"to": 1, "base": 1})
    assert (r.status_code, r.json()["error"], r.json()["findings"][0]["where"]) == (422, "secret_in_prompt", "label")
    _create(w)
    r = _report(w, ref_label=GH)
    assert (r.status_code, r.json()["findings"][0]["where"]) == (422, "ref_label")
    _no_secret_anywhere(w, caplog, AWS, GH, key_label)


def test_ordinary_prose_is_not_blocked(w):
    _create(w, "inl", mode="inline")
    prose = ("Explain our password policy: passwords need 12 characters.\nNever ask for an API key or token.\n"
             "password: \"{{pw}}\"\nUse a token budget of 500.")
    assert _save(w, prose).status_code == 200


def test_a_non_manager_gets_no_secret_oracle(w):
    _create(w, "inl", mode="inline")
    assert _call(w, "bob", "POST", f"/api/prompts/inl/versions?{_q(w)}", {"template": AWS, "base": 0}).status_code == 403
    assert _call(w, "carol", "POST", f"/api/prompts/inl/versions?{_q(w)}", {"template": AWS, "base": 0}).status_code == 404


def test_secret_override_is_off_by_default_and_audited(w, monkeypatch, caplog):
    from context_compiler import instance_settings
    caplog.set_level(logging.DEBUG)
    assert instance_settings.flag_on(pr.SECRET_OVERRIDE_SETTING) is False
    pid = _create(w, "inl", mode="inline")
    assert _save(w, f"Use {AWS}").status_code == 422
    monkeypatch.setenv(pr.SECRET_OVERRIDE_SETTING, "on")
    r = _save(w, f"Use {AWS}")
    assert r.status_code == 200, r.text
    assert r.json()["secret_scan"] == "overridden"
    assert [(f["kind"], f["line"]) for f in r.json()["findings"]] == [("aws_key", 1)]
    # the documented cost: the key is stored and every reader gets it back from resolve
    got = _call(w, "alice", "GET", f"/api/prompts/inl/resolve?{_q(w)}").json()
    assert got["template"] == f"Use {AWS}"
    w.seen.clear()  # the answers above carry the key by design; the audit/event/log checks follow
    rows = _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'prompt_secret_scan_overridden' "
                   "AND resource_id = %s", (pid,))
    assert len(rows) == 1 and rows[0][0] == w.users["admin"].name
    assert "aws_key" in rows[0][1] and "lines=1" in rows[0][1]
    # the override stores the text (that is what it is for); the audit rows, events and logs still never hold the key
    dump = json.dumps(_sql(w, "SELECT detail, resource_id, action FROM cc_audit_log"))
    dump += json.dumps(_sql(w, "SELECT event::text FROM cc_prompt_events"))
    assert AWS not in dump and AWS not in caplog.text


def test_local_install_also_blocks_and_reference_never_stores_text(w, monkeypatch):
    """Decision: the scan blocks in every install mode (owner: 'hosted' = the registry holds the text). The route has
    no install-mode branch; a local app is checked by switching the app's mode."""
    monkeypatch.setattr(w.app.state, "install_mode", "local", raising=False)
    _create(w, "inl", mode="inline")
    assert _save(w, f"Use {AWS}").status_code == 422
    _create(w)
    assert _call(w, "admin", "POST", f"/api/prompts/ref/versions?{_q(w)}",
                 {"template": TEXT, "content_hash": "a" * 64, "variables": [], "base": 0}).status_code == 400
    assert "ZZ-REFERENCE-TEXT-ZZ" not in json.dumps(_sql(w, "SELECT state::text FROM cc_prompt_state"))


# ---------------------------------------------------------------- gateway

@pytest.fixture
def gw(w):
    import psycopg
    from context_compiler import catalog, workspace_store
    from context_compiler.tool_access_api import _ToolSnapshotCache
    _create(w)
    assert _report(w).status_code == 200
    assert _call(w, "admin", "PUT", f"/api/prompts/ref/labels/production?{_q(w)}", {"version": 1, "base": 0}).status_code == 200

    class Pool:
        def connection(self, timeout=None):
            return psycopg.connect(w.dsn)
    snaps = _ToolSnapshotCache("shared")

    def snapshot():
        with psycopg.connect(w.dsn) as c:
            return snaps.get(c)[0]

    def chain(ident):
        with psycopg.connect(w.dsn) as c:
            f = workspace_store.principal_facts(c, ident["principal"])
        return [catalog.principal2(ident["principal"], ident["role"], f["kind"], f["groups"], f["grants"], f["memberships"])]
    ident = {"workspace": w.ws, "principal": w.users["alice"].name, "role": "viewer",
             "chain": [w.users["alice"].name], "unattributed": False}
    return pg.PromptGateway(Pool(), snapshot, chain), ident


def test_gateway_refuses_to_inject_a_reference_prompt(gw):
    g, ident = gw
    with pytest.raises(pg.PromptRefusal) as e:
        g.resolve(ident, [("X-AQ-Prompt", "ref@production"), ("X-AQ-Prompt-Vars", '{"name": "A"}')])
    assert (e.value.status, e.value.code) == (409, "prompt_reference_mode")


def test_gateway_records_the_version_used_without_text(gw):
    g, ident = gw
    r = g.resolve(ident, [("X-AQ-Prompt-Used", "ref:v1")])
    assert r.text is None and r.version == 1 and r.hash == pr.content_hash(TEXT)["content_hash"]
    assert r.stamp()["prompt_recorded"] is True and r.stamp()["prompt_mode"] == "reference"
    for bad in ([("X-AQ-Prompt-Used", "ref@production")], [("X-AQ-Prompt-Used", "ref:v1"), ("X-AQ-Prompt", "ref:v1")],
                [("X-AQ-Prompt-Used", "ref:v1"), ("X-AQ-Prompt-Vars", "{}")], [("X-AQ-Prompt-Used", "ref:v01")]):
        with pytest.raises(pg.PromptRefusal) as e:
            g.resolve(ident, bad)
        assert e.value.status == 400
    with pytest.raises(pg.PromptRefusal) as e:
        g.resolve(ident, [("X-AQ-Prompt-Used", "ref:v9")])
    assert e.value.code == "prompt_version_unknown"


def test_an_old_core_without_the_detector_fails_closed(w, monkeypatch):
    from context_compiler import _core
    pid = _create(w, "inl", mode="inline")
    monkeypatch.delattr(_core, "safety_secret_findings")
    r = _save(w, "Hi there")
    assert (r.status_code, r.json()["error"]) == (503, "secret scan unavailable")
    (state,) = _sql(w, "SELECT state FROM cc_prompt_state WHERE asset_id = %s", (pid,))[0]
    assert not state.get("versions")


def test_used_header_for_an_unreadable_prompt_is_404(gw, w):
    g, ident = gw
    for who, ws in (("carol", w.ws), ("eve", w.ws2)):
        other = {**ident, "principal": w.users[who].name, "chain": [w.users[who].name], "workspace": ws}
        with pytest.raises(pg.PromptRefusal) as e:
            g.resolve(other, [("X-AQ-Prompt-Used", "ref:v1")])
        assert (e.value.status, e.value.code) == (404, "prompt_not_found")
