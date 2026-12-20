"""Opt-in embedded content capture (spec 2026-11-21-embedded-content-capture) on real PostgreSQL, with canary strings:
default off stores no text anywhere; on (Standard) stores the redacted text only in cc_content; Encrypted stores
ciphertext only; Sealed, a workspace turned off after the host fetched its bundle, and a client profile that says off
all refuse a forged or stale content upload and store nothing."""
import json
import time

import pytest

from _scratch_pg import requires_postgres
from _embedded_pg import MODEL, reply, runtime_for, text_columns_containing
from test_runtime_api_pg import w, _sql, _upload  # noqa: F401 - `w` is the fixture
from context_compiler import embedded_content, privacy_mode as pm, protection_settings as ps

pytestmark = requires_postgres
PROMPT = "CANARYPROMPT7731 please mail zzcanary.person@cmornfk.crq the notes"
ANSWER = "CANARYREPLY5519 done"
EMAIL = "zzcanary.person@cmornfk.crq"


def _now():
    return int(time.time() * 1000)


def _setting(w, **kw):
    """Workspace overrides (content_storage on|off|None, privacy_mode ...)."""
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        pm.ensure_schema(conn)
        ps.save(conn, w.a, {"privacy_mode": kw.get("privacy_mode"), "content_storage": kw.get("content_storage"),
                            "debug_logs": None}, "test")
        conn.commit()


def _call(w, **kw):
    rt = runtime_for(w.app, w.toks["sp"]["token"], w.a)
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": PROMPT}]}).encode()
    with rt.acting_as(project=w.prj_a, run="runC"):
        c = rt.begin("/v1/messages", {"content-type": "application/json", "X-CC-Project": w.prj_a}, body)
        assert c.reply(200, reply(ANSWER, input_tokens=40, output_tokens=5))["ok"]
        c.close()
    rt.close()
    return rt


def _forged(rid="forged1"):
    return [{"kind": "content", "request_id": rid, "ts": _now(), "seq": 1, "role": "user", "text": "FORGEDCANARY42 hi",
             "run_id": "runC"}]


@pytest.fixture
def on(w, monkeypatch):
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")  # the install floor: the control plane's own env
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ab" * 32)
    return w


def _stored(w):
    return _sql(w, "SELECT source_type, protection, original_text FROM cc_content ORDER BY source_type")


def test_default_is_off_nothing_leaks_and_a_forged_upload_is_refused(w):
    _call(w)
    for canary in ("CANARYPROMPT7731", "CANARYREPLY5519", EMAIL):
        assert text_columns_containing(w.dsn, canary) == [], canary
    assert _sql(w, "SELECT count(*) FROM cc_embedded_content")[0][0] == 0
    r = _upload(w, _forged())
    assert r.status_code == 200 and r.json()["accepted"] == 0
    assert r.json()["refusals"][0]["code"] == "content_not_permitted"
    assert text_columns_containing(w.dsn, "FORGEDCANARY42") == []


def test_standard_stores_redacted_text_in_cc_content_only(on):
    w = on
    _setting(w, content_storage="on")
    _call(w)
    rows = _stored(w)
    assert [r[0] for r in rows] == ["emb_prompt", "emb_reply"] and {r[1] for r in rows} == {"redacted"}
    assert "CANARYPROMPT7731 please mail" in rows[0][2] and EMAIL not in rows[0][2]
    assert "CANARYREPLY5519" in rows[1][2]
    assert text_columns_containing(w.dsn, EMAIL) == []
    link = _sql(w, "SELECT role, run_id IS NOT NULL FROM cc_embedded_content ORDER BY seq")
    assert link == [("user", True), ("assistant", True)]


def test_encrypted_stores_ciphertext_only(on):
    w = on
    _setting(w, content_storage="on", privacy_mode="encrypted")
    _call(w)
    rows = _stored(w)
    assert len(rows) == 2 and {r[1] for r in rows} == {"encrypted"}
    for canary in ("CANARYPROMPT7731", "CANARYREPLY5519", EMAIL):
        assert text_columns_containing(w.dsn, canary) == [], canary


def test_sealed_refuses_even_a_forged_upload(on):
    w = on
    _setting(w, content_storage="on", privacy_mode="sealed")
    _call(w)
    assert _stored(w) == []
    r = _upload(w, _forged())
    assert r.json()["refusals"][0]["code"] == "content_not_permitted"
    assert text_columns_containing(w.dsn, "FORGEDCANARY42") == []
    assert text_columns_containing(w.dsn, "CANARYPROMPT7731") == []


def test_a_host_holding_a_stale_bundle_is_refused_once_the_workspace_turns_off(on):
    w = on
    _setting(w, content_storage="on")
    rt = runtime_for(w.app, w.toks["sp"]["token"], w.a)
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": PROMPT}]}).encode()
    with rt.acting_as(project=w.prj_a, run="runC"):
        c = rt.begin("/v1/messages", {"content-type": "application/json", "X-CC-Project": w.prj_a}, body)  # bundle fetched: on
        _setting(w, content_storage="off")  # the setting changes before the upload
        assert c.reply(200, reply(ANSWER, input_tokens=40, output_tokens=5))["ok"]
        c.close()
    rt.close()
    assert _stored(w) == []
    assert text_columns_containing(w.dsn, "CANARYPROMPT7731") == []
    assert _sql(w, "SELECT count(*) FROM cc_auth_events WHERE outcome = 'content_not_permitted'")[0][0] >= 1


def test_a_client_profile_that_says_off_wins_over_a_workspace_on(on, monkeypatch):
    import psycopg
    w = on
    _setting(w, content_storage="on")
    with psycopg.connect(w.dsn) as conn:
        assert embedded_content.policy(conn, w.a, "x")["store"] is True
        monkeypatch.setattr(embedded_content, "_client_levels", lambda *a: {"content_storage": "off"})
        assert embedded_content.policy(conn, w.a, "x") == {"store": False, "mode": "standard"}
    _call(w)
    assert _stored(w) == []


def test_policy_fails_closed(w, monkeypatch):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        assert embedded_content.policy(conn, w.a, "x")["store"] is False  # install floor off by default
        monkeypatch.setattr(ps, "read_rows", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        assert embedded_content.policy(conn, w.a, "x") == {"store": False, "mode": "standard"}


# ---- the read path: the content state of each request on the run page ----

def _requests(w, can_view):
    from context_compiler import runtime_api
    rid = runtime_api.run_uuid(w.a, "runC")
    return w.app.state.database().query_run_requests(rid, None, "", can_view)["requests"]


def test_read_path_states_stored_withheld_and_never_ciphertext(on):
    w = on
    _setting(w, content_storage="on")
    _call(w)
    seen = _requests(w, True)
    assert len(seen) == 1 and seen[0]["content"]["state"] == "stored"
    items = seen[0]["content"]["items"]
    assert [i["role"] for i in items] == ["user", "assistant"] and "CANARYPROMPT7731" in items[0]["text"]
    assert EMAIL not in json.dumps(seen)
    hidden = _requests(w, False)[0]["content"]
    assert hidden["state"] == "withheld" and all("text" not in i for i in hidden["items"])


def test_read_path_encrypted_shows_no_text(on):
    w = on
    _setting(w, content_storage="on", privacy_mode="encrypted")
    _call(w)
    c = _requests(w, True)[0]["content"]
    assert c["state"] == "encrypted" and all("text" not in i for i in c["items"])


def test_read_path_says_why_when_nothing_is_stored(on):
    w = on
    _setting(w, content_storage="off")
    _call(w)
    assert _requests(w, True)[0]["content"]["state"] == "not_stored_by_policy"
    _setting(w, content_storage="on", privacy_mode="sealed")
    assert _requests(w, True)[0]["content"]["state"] == "sealed"
    _setting(w, content_storage="on")  # on now, but this call uploaded nothing
    assert _requests(w, True)[0]["content"]["state"] == "not_uploaded"
