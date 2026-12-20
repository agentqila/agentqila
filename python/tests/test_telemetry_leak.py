"""The proof (spec Phase A "Leak test"): a realistic proxied session exported at debug leaks nothing.

The session is four requests, one per tool result as a real client sends them:
1. A streamed request whose tool output holds a secret and a file path, after a Bash call with arguments.
2. A user rejection with the interrupt marker.
3. A public MCP server's tool call.
4. A private MCP server's call (server name with capitals and a space), its result holding an email address.
The runaway guard warns from the second request on, and a custom rule with a user-specific id, name and message warns
on every request. Everything the exporter would hand to the OpenTelemetry SDK must
be catalogued for its signal, pass its kind, contain no string from the inputs (paths, arguments, user id, host name,
secret, prompt, email, private MCP server and tool names, rule id, name and message) and carry ids only as 16-hex
pseudonyms.
"""
import socket
import uuid

import pytest

from proxy_session import Sink, load_proxy, start
from telemetry_assert import check_clean, record_items, sdk_items
from context_compiler.guard import Limit, RunawayGuard
from context_compiler.guard_store import builtin_ids
from context_compiler.telemetry_guard import ExportGuard
from context_compiler.telemetry_records import RecordingExporter
from context_compiler.trace import TraceWriter

KEY = bytes(range(32))
SESSION = str(uuid.uuid4())
USER_ID = f"user_5f3c9a1e77d24b0c_account_9a8b7c6d-1111-4222-8333-944455556666_session_{SESSION}"
SECRET = "sk-ant-api03-" + "A" * 40
PATH = r"C:\Users\alice\secret-project\memo.txt"
EMAIL = "alice.smith@acme-corp.example"
PROMPT = f"Summarize the acme merger memo for the board and mail it to {EMAIL}"
PRIVATE_TOOL = "mcp__Acme Internal__lookup_customer"
RULE = {"id": "alice-acme-merger-watch", "name": "Alice's Acme merger watch", "mode": "enforce",
        "on": "before_request", "scope": "session",
        "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
        "then": [{"action": "warn", "message": "Merger-watch: Alice is spending on the Acme deal"}]}
BASH = f"cat {PATH} --token {SECRET}"
RM = "rm -rf /home/alice/secret-project"
REJECT = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
          "the new_string was NOT written to the file). STOP what you are doing and wait for the user to tell you "
          "how to proceed.")
HOST = socket.gethostname()
CORPUS = (["alice", "secret-project", "memo.txt", "acme merger", "sk-ant-api03", "A" * 20, "rm -rf", "--token",
           "5f3c9a1e77d24b0c", "9a8b7c6d-1111", SESSION, KEY.hex(), EMAIL, "acme-corp", "acme internal",
           "lookup_customer", "get_issue", "merger-watch", "merger watch", "spending on the acme deal"] + ([HOST] if len(HOST) >= 6 else []))


def _turns():
    r1 = [{"role": "user", "content": PROMPT},
          {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_a1", "name": "Bash",
                                             "input": {"command": BASH}}]},
          {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_a1",
                                        "content": f"memo contents\nexport ANTHROPIC_API_KEY={SECRET}\nsaved {PATH}"}]}]
    r2 = r1 + [{"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_a2", "name": "Bash",
                                                  "input": {"command": RM}}]},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_a2", "is_error": True,
                                             "content": REJECT},
                                            {"type": "text", "text": "[Request interrupted by user for tool use]"},
                                            {"type": "text", "text": f"Do not delete {PATH}"}]}]
    r3 = r2 + [{"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_a3", "name": "mcp__github__get_issue",
                                                  "input": {"repo": "alice/secret-project", "number": 7}}]},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_a3",
                                             "content": "issue 7 of alice/secret-project"}]}]
    r4 = r3 + [{"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_a4", "name": PRIVATE_TOOL,
                                                  "input": {"email": EMAIL}}]},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_a4",
                                             "content": f"customer record: Alice Smith <{EMAIL}>, tier gold"}]}]
    return [r1, r2, r3, r4]


def _body(messages, stream):
    return {"model": "claude-opus-5-5", "max_tokens": 64, "stream": stream, "metadata": {"user_id": USER_ID},
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}},
                      {"name": "mcp__github__get_issue", "input_schema": {"type": "object"}},
                      {"name": PRIVATE_TOOL, "input_schema": {"type": "object"}}],
            "messages": messages}


def run_session(proxy, monkeypatch, exporter) -> Sink:
    sink = Sink()
    monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    monkeypatch.setattr(proxy, "guard", RunawayGuard())
    proxy.guard.apply_snapshot(settings={"session_usd": Limit(0.0001, None)},  # warns from the second request
                               rules=[RULE])
    s = start(proxy, monkeypatch, TraceWriter(sink, exporter=exporter))
    try:
        for i, msgs in enumerate(_turns()):
            status, _ = s.post(_body(msgs, stream=(i == 0)),
                               headers={"x-claude-code-session-id": SESSION, "x-api-key": SECRET})
            assert status == 200
        assert s.settle(len(_turns()))
    finally:
        s.close()
    return sink


@pytest.fixture(scope="module")
def proxy():
    return load_proxy("cc_proxy_leak_test")


@pytest.fixture
def exported(proxy, monkeypatch):
    exp = RecordingExporter(ExportGuard("debug", KEY))
    sink = run_session(proxy, monkeypatch, exp)
    return exp, sink


def test_nothing_uncatalogued_or_user_specific_is_exported(exported):
    exp, _ = exported
    items, names = record_items(exp.records)
    assert check_clean(items, names, CORPUS, exp.guard) > 50


def test_the_session_exercised_every_signal(exported):
    exp, sink = exported
    assert len(exp.requests) == 4
    events = {lg["event"] for r in exp.records for lg in r["logs"]}
    assert "cc.turn.summary" in events and events & {"cc.secret.warned", "cc.secret.blocked"}
    spans = [s for r in exp.requests for s in r["spans"]]
    assert len(spans) == 4 and all(s["events"] for s in spans)  # debug: one cc.step event per component
    assert any(c["name"] == "upstream" for s in spans for c in s["children"])
    metrics = {m["name"] for r in exp.records for m in r["metrics"]}
    assert {"cc.requests", "gen_ai.client.token.usage", "cc.cost.usd", "cc.component.actions"} <= metrics
    assert any(r["component"] == "runaway_guard" and r["action"] == "warned" for r in sink.rows)


def test_guard_firings_are_exported_once_each_with_closed_values(exported):  # Review Focus 6
    exp, _ = exported
    fired = [lg for r in exp.firings for lg in r["logs"] if lg["event"] == "cc.guard.fired"]
    points = [m for r in exp.firings for m in r["metrics"] if m["name"] == "cc.guard.firings"]
    assert fired and len(fired) == len(points)
    rules = {p["attrs"]["cc.guard.rule"] for p in points}
    assert {"builtin.session_usd", "custom"} <= rules and rules <= set(builtin_ids()) | {"custom"}
    for p in points:
        a = p["attrs"]
        assert a["cc.guard.trigger"] in ("before_request", "after_response", "tool_call", "tool_result", "tick")
        assert a["cc.guard.mode"] in ("enforce", "shadow") and a["cc.guard.outcome"] in ("done", "shadow", "overridden")


@pytest.mark.parametrize("level,key", [("error", KEY), ("warn", KEY), ("info", KEY), ("debug", KEY), ("debug", None)])
def test_every_level_exports_nothing_uncatalogued_or_user_specific(proxy, monkeypatch, level, key):
    exp = RecordingExporter(ExportGuard(level, key))
    run_session(proxy, monkeypatch, exp)
    assert len(exp.requests) == 4 and exp.firings
    items, names = record_items(exp.records)
    assert check_clean(items, names, CORPUS, exp.guard) > 0
    points = [m for r in exp.firings for m in r["metrics"] if m["name"] == "cc.guard.firings"]
    assert {p["attrs"].get("cc.guard.rule") for p in points} >= {"builtin.session_usd", "custom"}  # every level
    if key is None:  # no key: ids are dropped (counted), never sent in clear
        assert not any(k.endswith(".id") for _, attrs in items for k in attrs)


def test_tool_decisions_leave_only_as_classes(exported):
    exp, sink = exported
    logs = [lg for r in exp.requests for lg in r["logs"] if lg["event"] == "cc.tool.decision"]
    assert {"approved", "rejected_user"} <= {lg["attrs"].get("cc.tool.outcome") for lg in logs}
    rejected = next(lg for lg in logs if lg["attrs"].get("cc.tool.outcome") == "rejected_user")
    assert rejected["attrs"]["cc.command_class"] == "rm" and rejected["attrs"]["cc.tool.interrupted"] is True
    tools = {m["attrs"].get("cc.tool") for r in exp.requests for m in r["metrics"] if m["name"] == "cc.tool.decisions"}
    # Each request classifies its newest user message only (one new result each); the private server is bounded.
    assert tools == {"Bash", "mcp:github", "mcp:other"}
    assert len(sink.decisions) == 4 and all(d["tool_use_id"] for d in sink.decisions)  # local rows keep the ids


@pytest.mark.parametrize("level,key", [("error", KEY), ("warn", KEY), ("info", KEY), ("debug", KEY), ("debug", None)])
def test_every_level_through_the_real_sdk_exports_nothing_uncatalogued_or_user_specific(proxy, monkeypatch, level,
                                                                                        key):
    """Phase C: the same session through OtelExporter into the SDK's in-memory exporters."""
    pytest.importorskip("opentelemetry.sdk")
    try:
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter as InMemoryLogs
    except ImportError:  # pragma: no cover - older SDKs
        from opentelemetry.sdk._logs.export import InMemoryLogExporter as InMemoryLogs
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from context_compiler.otel import OtelExporter
    from context_compiler.otel_config import load_settings
    spans, reader, logs = InMemorySpanExporter(), InMemoryMetricReader(), InMemoryLogs()
    exp = OtelExporter(load_settings({"enabled": True, "level": level, "environment": "dev"}, {}),
                       span_exporter=spans, metric_reader=reader, log_exporter=logs, key=KEY)
    if key is None:  # no key (never the user's key file): pseudonyms off
        exp.guard = ExportGuard(level, None)
    try:
        run_session(proxy, monkeypatch, exp)
        assert exp.force_flush(5.0)
        items, names = sdk_items(spans, reader, logs)
        assert check_clean(items, names, CORPUS, exp.guard) > 0
        st = exp.status()
        assert st["record_failed"] == 0 and st["metrics"]["recorded"] > 0
        assert ("cc.guard.firings" in names) and ("cc.requests" in names)
        if level in ("info", "debug"):
            assert st["traces"]["exported"] >= 4
        else:
            assert level != "error" or st["traces"]["exported"] == 0
        if key is None:
            assert not any(k.endswith(".id") for _, attrs in items for k in attrs)
    finally:
        exp.shutdown(2.0)


def test_the_sdk_receives_only_clean_data_at_debug(proxy, monkeypatch):
    pytest.importorskip("opentelemetry.sdk")
    try:
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter as InMemoryLogs
    except ImportError:  # pragma: no cover - older SDKs
        from opentelemetry.sdk._logs.export import InMemoryLogExporter as InMemoryLogs
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from context_compiler.otel import OtelExporter
    from context_compiler.otel_config import load_settings
    spans, reader, logs = InMemorySpanExporter(), InMemoryMetricReader(), InMemoryLogs()
    exp = OtelExporter(load_settings({"enabled": True, "level": "debug", "environment": "dev"}, {}),
                       span_exporter=spans, metric_reader=reader, log_exporter=logs, key=KEY)
    try:
        run_session(proxy, monkeypatch, exp)
        assert exp.force_flush(5.0)
        items, names = sdk_items(spans, reader, logs)
        assert check_clean(items, names, CORPUS, exp.guard) > 50
        assert {"cc.tool.decision", "cc.guard.fired", "cc.step"} <= set(names)
    finally:
        exp.shutdown(2.0)
