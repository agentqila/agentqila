import http.client
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

from context_compiler.prompt_scoring.ask_first import AskFirst
from context_compiler.prompt_scoring.config import PromptScoringConfig

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))  # cc_proxy does `from cc_runs import RunTracker`
    # Never start a real scoring worker on whatever DB cc.config.json points at.
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_prompt_scoring_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    assert mod.prompt_scoring is None and mod.prompt_store is None and not mod.PROMPT_CFG.enabled
    return mod


def body(last_user="add a test", prev="Which module?"):
    return json.dumps({"model": "claude-opus-5-5", "system": "sys", "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": prev},
        {"role": "user", "content": last_user}]}).encode()


def test_prompt_parts_uses_configured_domain_when_request_has_none(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "PROMPT_CFG", PromptScoringConfig(enabled=True, domain_prompts={"claude-code": "Claims rules"}))
    p = proxy._prompt_parts(body(), "claude-code")
    assert p["domain"]["text"] == "Claims rules" and p["user"]["text"] == "add a test"


def test_ask_first_off_or_shadow_never_decides_inline(proxy, monkeypatch):
    p = proxy._prompt_parts(body(), "a")
    for mode in ("off", "shadow"):
        monkeypatch.setattr(proxy, "PROMPT_CFG", PromptScoringConfig(enabled=True, ask_first=mode))
        assert proxy._ask_first_decision(p, "c", "s") is None


def test_ask_first_block_records_and_remembers(proxy, monkeypatch):
    recorded = []

    class Store:
        def record_ask_first(self, e):
            recorded.append(e)

    class Gate:
        def p_ambiguous(self, u, p, timeout=1.0):
            return 0.99

    class Judge:
        def questions(self, u, p, timeout=4.0):
            return {"clarity": 5, "missing": [], "questions": ["Which test?"]}

    cfg = PromptScoringConfig(enabled=True, ask_first="block")
    monkeypatch.setattr(proxy, "PROMPT_CFG", cfg)
    monkeypatch.setattr(proxy, "prompt_store", Store())
    monkeypatch.setattr(proxy, "prompt_scoring", None)  # record synchronously into the fake store
    monkeypatch.setattr(proxy, "ask_first", AskFirst(cfg, Gate(), Judge()))
    p = proxy._prompt_parts(body(), "a")
    v = proxy._ask_first_decision(p, "conv", "00000000-0000-0000-0000-000000000001")
    assert v.action == "asked" and recorded[0]["action"] == "asked"
    again = proxy._ask_first_decision(p, "conv", "00000000-0000-0000-0000-000000000001")
    assert again.action == "overridden"


def _asking_first(proxy, monkeypatch):
    class Gate:
        def p_ambiguous(self, u, p, timeout=1.0):
            return 0.99

    class Judge:
        def questions(self, u, p, timeout=4.0):
            return {"clarity": 5, "missing": [], "questions": ["Which?"]}

    cfg = PromptScoringConfig(enabled=True, ask_first="block")
    monkeypatch.setattr(proxy, "PROMPT_CFG", cfg)
    monkeypatch.setattr(proxy, "prompt_store", None)
    monkeypatch.setattr(proxy, "ask_first", AskFirst(cfg, Gate(), Judge()))


def test_tool_result_turn_is_never_checked(proxy, monkeypatch):
    _asking_first(proxy, monkeypatch)
    b = json.dumps({"messages": [{"role": "user", "content": "run it"},
                                 {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]},
                                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}]}).encode()
    assert proxy._ask_first_decision(proxy._prompt_parts(b, "a"), "c", "s") is None


def test_machine_prompts_and_subagent_requests_are_never_checked(proxy, monkeypatch):
    _asking_first(proxy, monkeypatch)
    for machine in ("<task-notification>build finished</task-notification>",
                    "<local-command-stdout>ok</local-command-stdout>",
                    "Another Claude session sent a message: <cross-session-message from=\"p\">go</cross-session-message>"):
        b = json.dumps({"messages": [{"role": "user", "content": "run it"}, {"role": "assistant", "content": "ok"},
                                     {"role": "user", "content": machine}]}).encode()
        assert proxy._ask_first_decision(proxy._prompt_parts(b, "a"), "c", "s") is None, machine
    # a subagent's first request carries the parent agent's prompt: never judged as a person's
    p = proxy._prompt_parts(body(), "a")
    assert proxy._ask_first_decision(p, "c", "s", subagent=True) is None
    assert proxy._ask_first_decision(p, "c", "s").action == "asked"


def test_request_without_tools_is_never_checked(proxy, monkeypatch):
    _asking_first(proxy, monkeypatch)
    p = proxy._prompt_parts(body(), "a")
    assert proxy._ask_first_decision(p, "c", "s", has_tools=False) is None
    assert proxy._ask_first_decision(p, "c", "s", has_tools=True).action == "asked"


def test_is_messages_call(proxy):
    assert proxy._is_messages_call("/v1/messages")
    assert proxy._is_messages_call("/v1/messages?beta=true")
    assert not proxy._is_messages_call("/v1/messages/count_tokens")
    assert not proxy._is_messages_call("/v1/messages/count_tokens?beta=true")
    assert not proxy._is_messages_call("/v1/models")


@pytest.mark.parametrize("path,expect_scored", [
    ("/v1/messages?beta=true", True),
    ("/v1/messages/count_tokens?beta=true", False),
])
def test_count_tokens_is_never_scored_or_checked(proxy, monkeypatch, path, expect_scored):
    """Drives do_POST with fakes (no real tracker, sinks or upstream): only the
    Messages call itself is extracted, observed and ask-first checked."""
    parts_calls, observed, decided = [], [], []

    class Tracker:
        def begin(self, messages, workspace=""):
            return "00000000-0000-0000-0000-000000000002", "conv"

        def end_request(self, conv):
            pass

    class AQ:
        _dedup_store = None
        agent_id = "claude-code"

        def set_llm_model(self, m):
            pass

        def begin_request(self, tokens, **kw):
            pass

        def end_request(self):
            pass

        def prefetch(self, items, **kw):
            return 0

        def intercept_value(self, value, **kw):
            return value

    class Svc:
        def observe(self, *a, **k):
            observed.append((a, k))

        def submit(self, fn):
            return True

    monkeypatch.setattr(proxy, "PROMPT_CFG", PromptScoringConfig(enabled=True, ask_first="block"))
    monkeypatch.setattr(proxy, "tracker", Tracker())
    monkeypatch.setattr(proxy, "cc", AQ())
    monkeypatch.setattr(proxy, "prompt_scoring", Svc())
    monkeypatch.setattr(proxy, "prompt_store", None)
    monkeypatch.setattr(proxy, "ask_first", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    traces = []

    class Writer:  # never write trace rows to the real database
        def submit(self, trace):
            traces.append(trace)

    monkeypatch.setattr(proxy, "trace_writer", Writer())
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    real_parts = proxy._prompt_parts
    monkeypatch.setattr(proxy, "_prompt_parts", lambda b, a: parts_calls.append(b) or real_parts(b, a))
    monkeypatch.setattr(proxy, "_ask_first_decision", lambda *a, **k: decided.append(a))

    def no_upstream():
        raise ConnectionError("no upstream in tests")

    monkeypatch.setattr(proxy, "_connect", no_upstream)
    raw = json.dumps({"model": "m", "messages": [{"role": "user", "content": "add a test"}],
                      "tools": [{"name": "t"}]}).encode()
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.path, h.rfile, h.wfile = path, io.BytesIO(raw), io.BytesIO()
    h.headers = http.client.HTTPMessage()  # what BaseHTTPRequestHandler parses (the proxy reads get_all)
    h.headers["Content-Length"] = str(len(raw))
    h._send_error = lambda *a, **k: None  # D9 (hardening Task 9): _send_error(kind, exc)
    h.do_POST()
    assert bool(parts_calls) is expect_scored
    assert bool(observed) is expect_scored
    assert bool(decided) is expect_scored
    assert len(traces) == 1
    if expect_scored:
        kw = observed[0][1]
        assert kw["model"] == "m"  # the request's model prices the cost findings
        assert kw["run_id"] == traces[0].run_id and kw["turn_seq"] == 1  # run keys from the request thread


def test_block_mode_record_goes_through_worker(proxy, monkeypatch):
    _asking_first(proxy, monkeypatch)
    jobs = []

    class Svc:
        def submit(self, fn):
            jobs.append(fn)
            return True

    monkeypatch.setattr(proxy, "prompt_scoring", Svc())
    recorded = []

    class Store:
        def record_ask_first(self, e):
            recorded.append(e)

    monkeypatch.setattr(proxy, "prompt_store", Store())
    proxy._ask_first_decision(proxy._prompt_parts(body(), "a"), "c2", "s")
    assert recorded == [] and len(jobs) == 1
    jobs[0]()
    assert recorded[0]["action"] == "asked"


def test_scoring_enabled_without_postgres_is_switched_off_with_one_warning(proxy, caplog):
    cfg = PromptScoringConfig(enabled=True, ask_first="shadow")
    with caplog.at_level("WARNING", logger="cc_proxy"):
        store, scoring, ask = proxy._start_prompt_scoring(cfg, None)
    assert (store, scoring, ask) == (None, None, None)
    assert cfg.enabled is False
    msgs = [r.getMessage() for r in caplog.records if r.name == "cc_proxy"]
    assert len(msgs) == 1 and "Postgres" in msgs[0]


def test_scoring_disabled_starts_nothing_and_logs_nothing(proxy, caplog):
    cfg = PromptScoringConfig(enabled=False)
    with caplog.at_level("WARNING", logger="cc_proxy"):
        assert proxy._start_prompt_scoring(cfg, None) == (None, None, None)
    assert not [r for r in caplog.records if r.name == "cc_proxy"]


def test_missing_prompt_extract_warns_once_per_process(proxy, monkeypatch, caplog):
    import types
    monkeypatch.setitem(sys.modules, "context_compiler._core", types.ModuleType("context_compiler._core"))
    monkeypatch.setattr(proxy, "_warned_no_prompt_extract", False)
    with caplog.at_level("WARNING", logger="cc_proxy"):
        assert proxy._prompt_parts(body(), "a") is None
        assert proxy._prompt_parts(body(), "a") is None
    msgs = [r.getMessage() for r in caplog.records if r.name == "cc_proxy"]
    assert len(msgs) == 1 and "prompt_extract" in msgs[0]


def test_unparseable_body_returns_none_without_warning(proxy, caplog):
    with caplog.at_level("WARNING", logger="cc_proxy"):
        assert proxy._prompt_parts(b"not json", "a") is None
    assert not [r for r in caplog.records if r.name == "cc_proxy"]
