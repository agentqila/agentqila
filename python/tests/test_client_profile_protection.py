"""Client-profile protection (plan 2026-11-10): a client profile is the last protection level (install floor >
organization > workspace > client profile, strictest wins). It can only tighten. Covers the core resolver with four
levels, the managed clients file and API carrying the field, the Protection view naming the client profile as the
source, and the proxy applying the level (content storage, debug logs, privacy mode) to that client's requests only."""
from __future__ import annotations

import json

import pytest

from context_compiler import _core, client_profiles, privacy_mode as pm, protection_settings as ps

FLOOR = {"privacy_mode": "standard", "content_storage": "on", "debug_logs": "on", "known": True}
WS = {"privacy_mode": None, "content_storage": None, "debug_logs": None, "updated_at": None, "updated_by": None}


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    client_profiles.reset()
    yield
    client_profiles.reset()


def _load(table: dict) -> dict:
    a = client_profiles.load_text(json.dumps(table))
    assert a["ok"], a
    return a


# ---- core ----

def test_core_names_four_levels_and_resolves_the_client_level_last():
    assert list(_core.protection_levels()) == ["install_floor", "organization", "this_workspace", "client_profile"]
    r = _core.protection_resolve("content_storage", ["on", None, "on", "off"])
    assert r[:2] == ("off", 3)
    # looser than a level above: raised, never applied
    r = _core.protection_resolve("privacy_mode", ["encrypted", None, None, "standard"])
    assert (r[0], r[1], r[3]) == ("encrypted", 0, True)
    with pytest.raises(ValueError):
        _core.protection_resolve("debug_logs", [None] * 5)


def test_the_profile_field_is_validated_and_the_levels_come_back(fresh):
    _load({"clients": {"codex": {"protection": {"content_storage": "off", "privacy_mode": "sealed"}}}})
    eff = client_profiles.effective()
    assert eff["clients"]["codex"]["protection"] == {"content_storage": "off", "privacy_mode": "sealed"}
    assert eff["clients"]["codex"]["protection_levels"]["content_storage"] == "off"
    assert eff["clients"]["claude_code"]["protection_levels"] == {
        "privacy_mode": None, "content_storage": None, "debug_logs": None}
    res = client_profiles.resolve("/v1/responses", "codex_cli_rs/1")
    assert res["client"] == "codex" and res["protection_levels"]["privacy_mode"] == "sealed"


@pytest.mark.parametrize("body,code", [
    ({"privacy_mode": "strict"}, "bad_protection"), ({"content_storage": True}, "bad_protection"),
    ({"debug_logs": "maybe"}, "bad_protection"), ({"retention": "off"}, "unknown_field"),
    ({"redact_off": True}, "control_disable_attempt"), ({"api_key": "x"}, "secret_in_profile")])
def test_bad_protection_refuses_the_whole_file(fresh, body, code):
    before = client_profiles.effective()["digest"]
    a = client_profiles.load_text(json.dumps({"clients": {"codex": {"protection": body}}}))
    assert a["ok"] is False and code in [i["code"] for i in a["issues"]]
    assert client_profiles.effective()["digest"] == before  # the previous table stays in force


# ---- the Protection view ----

def test_view_names_the_client_profile_when_it_binds(fresh):
    _load({"clients": {"codex": {"protection": {"content_storage": "off", "privacy_mode": "encrypted"}}}})
    clients = ps.client_results(FLOOR, None, WS, client_profiles.effective())
    assert set(clients) == {"codex", "default"}  # claude_code sets nothing; the unknown-client default stores nothing
    cs = clients["codex"]["content_storage"]
    assert (cs["effective"], cs["source"], cs["raised"]) == ("off", "client_profile", False)
    pmode = clients["codex"]["privacy_mode"]
    assert (pmode["effective"], pmode["source"]) == ("encrypted", "client_profile")
    # enforced on every capture path (decision P12): no "partial" caveat on any field
    assert not any("partial" in clients["codex"][f] for f in ps.FIELDS)
    v = ps.view_from("w1", FLOOR, None, WS, key=True, can_edit=True, clients=clients)
    assert v["clients"]["codex"]["content_storage"]["source"] == "client_profile"
    assert v["fields"]["content_storage"]["effective"] == "on"  # the workspace view itself is unchanged


def test_a_level_above_wins_over_the_client_profile(fresh):
    _load({"clients": {"codex": {"protection": {"content_storage": "off", "debug_logs": "off"}}}})
    floor = {**FLOOR, "content_storage": "off"}
    ws = {**WS, "debug_logs": "off"}
    c = ps.client_results(floor, None, ws, client_profiles.effective())["codex"]
    assert (c["content_storage"]["effective"], c["content_storage"]["source"]) == ("off", "install_floor")
    assert (c["debug_logs"]["effective"], c["debug_logs"]["source"]) == ("off", "this_workspace")


# ---- the proxy ----

def _limits(proxy, res, ws="w1"):
    class T:
        client_resolution = res
        identity = {"workspace": ws, "unattributed": False}
    return proxy._client_limits(T())


def test_proxy_applies_the_profile_protection_to_that_client_only(fresh):
    import proxy_session
    proxy = proxy_session.load_proxy("cc_client_protection_limits")
    _load({"clients": {"codex": {"protection": {"content_storage": "off", "debug_logs": "off"}}}})
    ps.set_settings_source(lambda: {})
    try:
        codex = client_profiles.resolve("/v1/responses", "codex_cli_rs/1")
        codex["applied"] = True
        claude = client_profiles.resolve("/v1/messages", "claude-cli/2")
        claude["applied"] = True
        lim = _limits(proxy, codex)
        assert lim["store_content"] is False and lim["debug_logs"] is False
        lim = _limits(proxy, claude)
        assert lim["store_content"] is True and lim["debug_logs"] is True
    finally:
        ps.set_settings_source(None)


def test_proxy_profile_on_never_loosens_a_workspace_off(fresh):
    import proxy_session
    proxy = proxy_session.load_proxy("cc_client_protection_loosen")
    _load({"clients": {"codex": {"protection": {"content_storage": "on", "debug_logs": "on"}}}})
    ps.set_settings_source(lambda: {"w1": {"store_content": False, "debug_logs": False}})
    try:
        codex = client_profiles.resolve("/v1/responses", "codex_cli_rs/1")
        codex["applied"] = True
        lim = _limits(proxy, codex)
        assert lim["store_content"] is False and lim["debug_logs"] is False
    finally:
        ps.set_settings_source(None)


def test_proxy_sets_the_privacy_floor_per_request_and_resets_it(fresh):
    import proxy_session
    proxy = proxy_session.load_proxy("cc_client_protection_floor")
    _load({"clients": {"codex": {"protection": {"privacy_mode": "sealed"}}}})

    class T:
        client_resolution = None
        identity = None
    t = T()
    t.client_resolution = {**client_profiles.resolve("/v1/responses", "codex_cli_rs/1"), "applied": True}
    proxy._set_request_privacy_floor(t)
    assert pm.current_mode("w1") == "sealed"
    t.client_resolution = {**client_profiles.resolve("/v1/messages", "claude-cli/2"), "applied": True}
    proxy._set_request_privacy_floor(t)  # the next request on the same thread: no floor left over
    assert pm.current_mode("w1") == "standard"


# ---- privacy mode ----

def test_privacy_mode_takes_the_strictest_of_workspace_and_client_floor():
    pm.set_resolver(pm.PrivacyResolver(None))
    try:
        assert pm.current_mode("w1") == "standard"
        tok = pm.CURRENT_CLIENT_FLOOR.set("encrypted")
        try:
            assert pm.current_mode("w1") == "encrypted"
            assert pm.current_mode() == "encrypted"
        finally:
            pm.CURRENT_CLIENT_FLOOR.reset(tok)
        tok = pm.CURRENT_CLIENT_FLOOR.set("standard")  # a floor never loosens
        try:
            assert pm.current_mode("w1") == "standard"
        finally:
            pm.CURRENT_CLIENT_FLOOR.reset(tok)
    finally:
        pm.set_resolver(None)


def test_privacy_mode_client_floor_does_not_loosen_the_environment_floor(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "sealed")
    pm.set_resolver(pm.PrivacyResolver(None))
    try:
        tok = pm.CURRENT_CLIENT_FLOOR.set("encrypted")
        try:
            assert pm.current_mode("w1") == "sealed"
        finally:
            pm.CURRENT_CLIENT_FLOOR.reset(tok)
    finally:
        pm.set_resolver(None)


# ---- privacy mode on every capture path (plan 2026-11-11, decision P12) ----
# Paths that run off the request thread must read the matched client's floor too: the trace writer (run title),
# and the scoring worker (prompt usage, judge scores, readiness records). The request-thread captures (plan text,
# shell command, decision samples) are covered in their own test files.

import contextlib
import queue
import threading


@pytest.fixture
def clean_modes(monkeypatch):
    monkeypatch.delenv("CC_PRIVACY_MODE", raising=False)
    pm.set_resolver(None)
    pm.CURRENT_CLIENT_FLOOR.set(None)
    yield
    pm.set_resolver(None)


def _off_thread(fn):
    """Run fn on a fresh thread (no request context) and return its result."""
    box = {}
    t = threading.Thread(target=lambda: box.update(v=fn()))
    t.start()
    t.join(10)
    return box["v"]


def test_client_floor_of_reads_only_an_applied_profile():
    lv = {"protection_levels": {"privacy_mode": "sealed"}}
    assert pm.client_floor_of({**lv, "applied": True}) == "sealed"
    assert pm.client_floor_of(lv) is None  # not applied
    assert pm.client_floor_of({"applied": True, "protection_levels": {"privacy_mode": "bogus"}}) is None
    assert pm.client_floor_of(None) is None


def test_current_mode_takes_an_explicit_floor_and_never_loosens(clean_modes, monkeypatch):
    assert pm.current_mode("w1", client_floor="encrypted") == "encrypted"
    assert pm.current_mode("w1", client_floor="standard") == "standard"
    monkeypatch.setenv("CC_PRIVACY_MODE", "sealed")
    pm.set_resolver(pm.PrivacyResolver(None))
    assert pm.current_mode("w1", client_floor="encrypted") == "sealed"


def test_run_title_is_sealed_on_the_writer_thread_by_the_trace_client_floor(clean_modes):
    from context_compiler.runs import RunContext, run_delta
    from context_compiler.trace import TraceRecorder
    run = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
    t = TraceRecorder(agent_id="a", model="claude-opus-5-5")
    t.policy = {"client": "codex", "provider": "openai"}
    t.link(conversation_id="c", run=RunContext(run_id=run, parent_run_id=None, tool_use_id="", session_id=run,
                                               turn_seq=1, new_turn=True, first_request=False, title="fix the login"))
    t.client_resolution = {"applied": True, "protection_levels": {"privacy_mode": "sealed"}}
    d = _off_thread(lambda: run_delta(t, t.rows()))
    assert "login" not in d["title"] and d["title"].startswith("[SEALED")
    t.client_resolution = {"applied": False}  # no profile: the title is stored as before
    assert _off_thread(lambda: run_delta(t, t.rows()))["title"] == "fix the login"


def _worker_service():
    from context_compiler.prompt_scoring.service import PromptScoring
    svc = PromptScoring.__new__(PromptScoring)
    svc._queue = queue.Queue()
    return svc


def test_scoring_worker_jobs_read_the_submitting_requests_client_floor(clean_modes):
    svc = _worker_service()
    tok = pm.CURRENT_CLIENT_FLOOR.set("encrypted")
    try:
        assert svc.submit(lambda: pm.current_mode("w1"))
    finally:
        pm.CURRENT_CLIENT_FLOOR.reset(tok)
    assert svc.submit(lambda: pm.current_mode("w1"))  # a later request with no profile floor
    seen = []
    while not svc._queue.empty():
        job = svc._queue.get()
        seen.append(_off_thread(job))
        assert pm.CURRENT_CLIENT_FLOOR.get() is None  # nothing is left behind on the worker
    assert seen == ["encrypted", "standard"]


class _FakePool:
    def __init__(self):
        self.calls = []

    @contextlib.contextmanager
    def connection(self):
        pool = self

        class C:
            def execute(self, sql, params=None):
                pool.calls.append((sql, params))
                return self

            def fetchone(self):
                return (1, "new_task")

            def commit(self):
                pass
        yield C()


def test_judge_quotes_are_sealed_on_the_scoring_worker_under_the_client_floor(clean_modes):
    from context_compiler.prompt_scoring.store import PromptStore
    pool = _FakePool()
    store = PromptStore(pool)
    dims = [{"dimension": "clarity", "score": 50, "findings": [{"quote": "my secret plan", "note": "n"}]}]
    svc = _worker_service()
    tok = pm.CURRENT_CLIENT_FLOOR.set("sealed")
    try:
        svc.submit(lambda: store.save_scores("h", dims, "m"))
    finally:
        pm.CURRENT_CLIENT_FLOOR.reset(tok)
    _off_thread(svc._queue.get())
    saved = [p for sql, p in pool.calls if "cc_prompt_scores" in sql]
    assert saved and "secret plan" not in json.dumps(saved[0][3].obj) and "[SEALED" in json.dumps(saved[0][3].obj)


def test_readiness_questions_are_sealed_on_the_scoring_worker_under_the_client_floor(clean_modes):
    from context_compiler.readiness.store import ReadinessStore
    pool = _FakePool()
    store = ReadinessStore(pool)
    row = {"workspace_id": "w1", "instruction_key": "k", "instruction_version": "v", "mode": "warn", "status": "done",
           "questions": ["Which file is for the acme merger?"]}
    svc = _worker_service()
    tok = pm.CURRENT_CLIENT_FLOOR.set("sealed")
    try:
        svc.submit(lambda: store.record(row))
    finally:
        pm.CURRENT_CLIENT_FLOOR.reset(tok)
    _off_thread(svc._queue.get())
    (params,) = [p for sql, p in pool.calls if "INSERT INTO cc_readiness" in sql]
    assert params["qprot"] == "sealed" and "acme" not in json.dumps(params["questions"].obj)
