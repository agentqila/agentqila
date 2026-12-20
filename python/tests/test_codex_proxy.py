"""Codex tool definitions and compaction through the real HTTP proxy, with a fake upstream."""
import json

import pytest
import proxy_session as ps
import _leak_corpus as lc
from context_compiler import _core
from context_compiler.trace import TraceWriter


def additional(description="Read a file"):
    return {"type": "additional_tools", "role": "developer", "tools": [
        {"type": "function", "name": "read_file", "description": description,
         "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}]}


@pytest.fixture
def live(monkeypatch):
    proxy = ps.load_proxy("cc_codex_compat_test")
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    sink = ps.Sink()
    session = ps.start(proxy, monkeypatch, TraceWriter(sink))
    yield proxy, session, sink
    session.close()


def test_additional_tools_preserve_position_and_scan_schema_strings(live):
    proxy, session, _ = live
    request = {"model": "gpt-6.1-sol", "input": [
        {"role": "user", "content": "hello"}, additional(lc.AWS),
        {"role": "user", "content": "read"}]}
    status, _ = session.post(request, path="/v1/responses")
    assert status == 200
    sent = ps.Upstream.parsed[-1]
    assert sent["input"][1]["type"] == "additional_tools"
    assert lc.AWS not in json.dumps(sent)
    assert sent["input"][1]["tools"][0]["parameters"] == request["input"][1]["tools"][0]["parameters"]


@pytest.mark.parametrize("item", [
    {"type": "additional_tools", "role": "user", "tools": []},
    {"type": "additional_tools", "role": "developer", "tools": "hidden"},
    {"type": "additional_tools", "role": "developer", "tools": ["hidden"]},
])
def test_malformed_additional_tools_are_refused(live, item):
    _, session, _ = live
    status, _ = session.post({"model": "gpt-6.1-sol", "input": [item]}, path="/v1/responses")
    assert status == 400
    assert not ps.Upstream.parsed


def test_compaction_scans_both_directions_keeps_ciphertext_and_records_usage(live, monkeypatch):
    proxy, session, sink = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    reply = {"object": "response.compaction", "id": "cmp_test", "output": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": lc.AWS}]},
        {"type": "compaction", "encrypted_content": "opaque-unchanged"}],
        "usage": {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24,
                  "input_tokens_details": {"cached_tokens": 10}}}
    ps.Upstream.next_json.append(reply)
    request = {"model": "gpt-6.1-sol", "input": [additional(), {"role": "user", "content": lc.AWS}]}
    status, raw = session.post(request, path="/v1/responses/compact")
    assert status == 200
    assert lc.AWS not in json.dumps(ps.Upstream.parsed[-1])
    result = json.loads(raw)
    assert lc.AWS not in raw.decode()
    assert result["output"][1] == reply["output"][1]
    assert session.settle(1)
    assert len(proxy.pg_sink.usage) == 1
    assert proxy.pg_sink.usage[0]["cache_read_tokens"] == 10
    assert _core.shape_route("GET", "/v1/responses/compact") == "unsupported"
    continued = json.loads(_core.shape_try_slots("openai_responses", json.dumps({"input": result["output"]})))
    assert continued["ok"]


def test_compaction_never_runs_local_compression(live, monkeypatch):
    proxy, session, _ = live
    def unexpected(*args, **kwargs):
        pytest.fail("compaction history must be scanned without local compression")
    monkeypatch.setattr(proxy, "_compress_openai_chat", unexpected)
    ps.Upstream.next_json.append({"object": "response.compaction", "output": []})
    request = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "unchanged history"}]}
    assert session.post(request, path="/v1/responses/compact")[0] == 200
    assert ps.Upstream.parsed[-1] == request


def test_native_compaction_trigger_is_control_only_and_history_is_not_compressed(live, monkeypatch):
    proxy, session, _ = live
    def unexpected(*args, **kwargs):
        pytest.fail("native compaction history must not be compressed locally")
    monkeypatch.setattr(proxy, "_compress_openai_chat", unexpected)
    body = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "history"},
                                               {"type": "compaction_trigger"}]}
    assert session.post(body, path="/v1/responses")[0] == 200
    assert ps.Upstream.parsed[-1] == body
    for items in ([{"type": "compaction_trigger", "text": "hidden"}],
                  [{"type": "compaction_trigger"}, {"role": "user", "content": "later"}]):
        status, _ = session.post({"model": "gpt-6.1-sol", "input": items}, path="/v1/responses")
        assert status == 400
    assert len(ps.Upstream.parsed) == 1


def test_codex_configuration_update_is_forwarded_unchanged(live):
    # Codex 0.167 appends this control item after the user message (observed 2026-11-12)
    _, session, _ = live
    cu = {"type": "configuration_update", "reasoning": {"effort": "high"}}
    body = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "hello"}, cu]}
    assert session.post(body, path="/v1/responses")[0] == 200
    assert ps.Upstream.parsed[-1]["input"][-1] == cu
    status, _ = session.post({"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "x"},
                                                               {"type": "hologram", "text": "t"}]}, path="/v1/responses")
    assert status == 400
    assert len(ps.Upstream.parsed) == 1


COMPACTION_ITEM = {"type": "compaction", "id": "cmp_stub",
                   "encrypted_content": "gAAAAABpZ2xvYmFsX3N0dWJfY29tcGFjdGlvbl9vcGFxdWVfYmxvYl8wMTIzNDU2Nzg5QUJDREVG+/=="}


COMPACTION_TYPES = ["compaction", "compaction_summary", "context_compaction"]


def _compaction_v2_events(item=COMPACTION_ITEM):
    base = {"id": "resp_cmp", "object": "response", "model": "gpt-6.1-sol"}
    done = {**base, "status": "completed", "output": [item],
            "usage": {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}}
    return [{"type": "response.created", "sequence_number": 0, "response": {**base, "status": "in_progress", "output": []}},
            {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": item},
            {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": item},
            {"type": "response.completed", "sequence_number": 3, "response": done}]


def _compaction_v2_request(stream):
    return {"model": "gpt-6.1-sol", "stream": stream, "input": [
        {"role": "user", "content": "history"}, {"type": "compaction_trigger"},
        {"type": "configuration_update", "reasoning": {"effort": "high"}}]}


@pytest.mark.parametrize("kind", COMPACTION_TYPES)
def test_compaction_v2_streamed_reply_keeps_exactly_one_compaction_item(live, kind):
    # Codex 0.167 remote compaction v2: one compaction output item (Codex also reads the `compaction_summary` alias
    # and `context_compaction`), passed through unchanged; before the fix an alias became a notice `message`
    _, session, _ = live
    item = {**COMPACTION_ITEM, "type": kind}
    events = _compaction_v2_events(item)
    ps.Upstream.next_sse.append("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())
    status, raw = session.post(_compaction_v2_request(True), path="/v1/responses")
    assert status == 200
    assert ps.Upstream.parsed[-1] == _compaction_v2_request(True)
    got = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: {")]
    items = [e["item"] for e in got if e["type"] in ("response.output_item.added", "response.output_item.done")]
    assert items == [item, item]
    final = [e for e in got if e["type"] == "response.completed"]
    assert len(final) == 1 and final[0]["response"]["output"] == [item]


@pytest.mark.parametrize("kind", COMPACTION_TYPES)
def test_compaction_v2_whole_reply_keeps_exactly_one_compaction_item(live, kind):
    _, session, _ = live
    item = {**COMPACTION_ITEM, "type": kind}
    ps.Upstream.next_json.append(_compaction_v2_events(item)[-1]["response"])
    status, raw = session.post(_compaction_v2_request(False), path="/v1/responses")
    assert status == 200
    assert json.loads(raw)["output"] == [item]


def test_compaction_v2_reply_without_ciphertext_or_unknown_type_is_withheld(live):
    _, session, _ = live
    for bad in ({"type": "compaction", "id": "cmp_x", "summary": "plain text"}, {"type": "hologram", "text": "t"}):
        ps.Upstream.next_json.append(_compaction_v2_events(bad)[-1]["response"])
        status, raw = session.post(_compaction_v2_request(False), path="/v1/responses")
        assert status == 200
        out = json.loads(raw)["output"]
        assert len(out) == 1 and out[0]["type"] == "message" and "withheld" in out[0]["content"][0]["text"]


@pytest.mark.parametrize("content_type", [None, "application/json"])
def test_explicit_stream_is_guarded_even_without_sse_content_type(live, monkeypatch, content_type):
    proxy, session, _ = live
    original = ps.Upstream.send_header
    def header(self, name, value):
        if name.lower() == "content-type":
            if content_type is None:
                return
            value = content_type
        return original(self, name, value)
    monkeypatch.setattr(ps.Upstream, "send_header", header)
    response = {"id": "resp_stream", "object": "response", "model": "gpt-6.1-sol", "status": "completed",
                "output": [], "usage": {"input_tokens": 20, "output_tokens": 4,
                                          "input_tokens_details": {"cached_tokens": 10}}}
    events = [{"type": "response.created", "response": {**response, "status": "in_progress"}},
              {"type": "response.completed", "response": response}]
    ps.Upstream.next_sse.append("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())
    status, raw, headers = session.post({"model": "gpt-6.1-sol", "input": "hello", "stream": True},
                                       path="/v1/responses", full=True)
    assert status == 200 and headers["Content-Type"] == "text/event-stream"
    assert b"response.completed" in raw
    assert session.settle(1)
    assert len(proxy.pg_sink.usage) == 1
    assert proxy.pg_sink.usage[0]["cache_read_tokens"] == 10


def test_codex_proxy_prints_deprecation_and_points_at_profiles():
    import subprocess
    import sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[2] / "scripts" / "codex_proxy.py"
    done = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0
    assert "docs/client-profiles.md" in done.stdout
    assert "deprecated" in done.stdout.lower()


def test_codex_proxy_prints_runtime_deprecation_notice(monkeypatch, capsys):
    import importlib.util
    import sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[2] / "scripts" / "codex_proxy.py"
    spec = importlib.util.spec_from_file_location("codex_proxy_notice_test", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def stop(*a, **k):
        raise RuntimeError("stop before the server starts")
    monkeypatch.setattr(mod.importlib.util, "spec_from_file_location", stop)
    monkeypatch.setattr(sys, "argv", ["codex_proxy.py"])
    import os
    real_env, real_path = os.environ, sys.path
    env_before, path_before = dict(real_env), list(real_path)
    # main() prepends to sys.path and updates os.environ: give it throwaway copies so nothing leaks.
    monkeypatch.setattr(os, "environ", dict(real_env))
    monkeypatch.setattr(sys, "path", list(real_path))
    with pytest.raises(RuntimeError):
        mod.main()
    assert os.environ.get("CC_PROXY_PORT") == "8761" and sys.path != path_before  # main did mutate the copies
    assert dict(real_env) == env_before and list(real_path) == path_before  # the real ones are untouched
    err = capsys.readouterr().err
    assert "DEPRECATED" in err and "docs/client-profiles.md" in err


CANARY = "zqxcanary7731"


def _diag_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("responses_item_diag ")]


@pytest.mark.parametrize("stream", [True, False])
def test_compaction_diagnostic_is_one_token_only_line(live, caplog, stream):
    _, session, _ = live
    item = {"type": "compaction", "id": f"cmp_{CANARY}", "encrypted_content": f"opaque{CANARY}"}
    if stream:
        events = _compaction_v2_events(item)
        ps.Upstream.next_sse.append("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())
    else:
        ps.Upstream.next_json.append(_compaction_v2_events(item)[-1]["response"])
    body = _compaction_v2_request(stream)
    body["input"][0]["content"] = f"history {CANARY}"
    body[f"x_{CANARY}"] = CANARY
    caplog.set_level("WARNING", logger="cc_proxy")
    assert session.post(body, path="/v1/responses")[0] == 200
    lines = _diag_lines(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    assert CANARY not in line
    assert "trigger=yes" in line and f"stream={'yes' if stream else 'no'}" in line
    assert "final_in=compaction(encrypted_content+id+type)" in line
    assert "final_out=compaction(encrypted_content+id+type)" in line
    assert "compaction_trigger(type)" in line
    assert all(ch.isalnum() or ch in "_.-=*+,() " for ch in line.split(" ", 1)[1].replace("x_", ""))


def test_withheld_item_diagnostic_names_the_reason(live, caplog):
    _, session, _ = live
    caplog.set_level("WARNING", logger="cc_proxy")
    ps.Upstream.next_json.append({"id": "r", "object": "response", "status": "completed",
                                  "output": [{"type": "hologram", "text": CANARY}]})
    assert session.post({"model": "gpt-6.1-sol", "input": "hi"}, path="/v1/responses")[0] == 200
    lines = _diag_lines(caplog)
    assert len(lines) == 1 and CANARY not in lines[0]
    assert "final_in=hologram(text+type)" in lines[0] and "final_out=message(" in lines[0]
    assert "unknown_item_withheld" in lines[0] and "trigger=no" in lines[0]


def test_plain_reply_writes_no_diagnostic(live, caplog):
    _, session, _ = live
    caplog.set_level("WARNING", logger="cc_proxy")
    assert session.post({"model": "gpt-6.1-sol", "input": "hi"}, path="/v1/responses")[0] == 200
    assert _diag_lines(caplog) == []


@pytest.mark.parametrize("kind", COMPACTION_TYPES)
@pytest.mark.parametrize("opening", [{}, {"encrypted_content": None}])
def test_compaction_v2_stream_with_an_opening_copy_without_ciphertext(live, kind, opening):
    # the provider's `output_item.added` may carry the item before its ciphertext; the delivered item must still
    # be the one compaction item (before the fix the opening copy turned every copy into a notice message)
    _, session, _ = live
    item = {**COMPACTION_ITEM, "type": kind}
    added = {"type": kind, "id": item["id"], **opening}
    events = _compaction_v2_events(item)
    events[1]["item"] = added
    ps.Upstream.next_sse.append("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())
    status, raw = session.post(_compaction_v2_request(True), path="/v1/responses")
    assert status == 200
    got = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: {")]
    assert [e["item"] for e in got if e["type"] == "response.output_item.added"] == [added]
    assert [e["item"] for e in got if e["type"] == "response.output_item.done"] == [item]
    assert [e["response"]["output"] for e in got if e["type"] == "response.completed"] == [[item]]


# ── decision W20: unknown items under the Codex profile (scan_and_forward) ──────────────────────────────────────────

CODEX_UA = {"User-Agent": "codex_cli_rs/0.167.0 (Windows 10.0.26200; x86_64) vscode/1.99"}


def _unknown_status(session):
    status, raw = session.get("/__cc_status")
    assert status == 200
    return json.loads(raw).get("unknown_items") or {}


def test_codex_unknown_text_item_is_scanned_and_forwarded_unchanged(live):
    _, session, _ = live
    clean = {"type": "agent_message", "id": "am_1", "content": [{"kind": "note", "text": "plain words"}]}
    body = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "hello"}, clean]}
    assert session.post(body, path="/v1/responses", headers=CODEX_UA)[0] == 200
    assert ps.Upstream.parsed[-1]["input"][-1] == clean  # unchanged, not compressed
    # a secret inside the unknown item is caught like one in a message (block mode)
    dirty = {"type": "agent_message", "id": "am_2", "content": [{"kind": "note", "text": f"use {lc.AWS} now"}]}
    body = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "hello"}, dirty]}
    assert session.post(body, path="/v1/responses", headers=CODEX_UA)[0] == 200
    assert lc.AWS not in json.dumps(ps.Upstream.parsed[-1])
    st = _unknown_status(session)
    row = [r for r in st["items"] if r["type"] == "agent_message" and r["direction"] == "request"]
    assert row and row[0]["action"] == "forwarded" and row[0]["client"] == "codex" and row[0]["client_version"] == "0.167.0"
    assert any(v["client"] == "codex" and v["client_version"] == "0.167.0" for v in st["versions"])
    assert "plain words" not in json.dumps(st)


@pytest.mark.parametrize("item", [
    {"type": "tool_search_call", "call_id": "c1", "arguments": "{}"},
    {"type": "tool_search_output", "call_id": "c1", "output": "o"},
    {"type": "future_thing", "payload": {"name": "x"}},
])
def test_codex_unknown_tool_like_item_is_still_refused(live, item):
    _, session, _ = live
    body = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "hello"}, item]}
    assert session.post(body, path="/v1/responses", headers=CODEX_UA)[0] == 400
    assert not ps.Upstream.parsed


def test_unknown_item_refused_for_other_clients_and_under_the_kill_switch(live, monkeypatch):
    _, session, _ = live
    body = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "x"}, {"type": "agent_message", "text": "t"}]}
    assert session.post(body, path="/v1/responses")[0] == 400  # not Codex: the default profile refuses
    monkeypatch.setenv("CC_UNKNOWN_ITEMS", "refuse")
    assert session.post(body, path="/v1/responses", headers=CODEX_UA)[0] == 400
    assert not ps.Upstream.parsed


def test_codex_unknown_reply_item_is_delivered_whole_and_streamed(live):
    _, session, _ = live
    item = {"type": "agent_message", "id": "am_r", "text": "reply words"}
    ps.Upstream.next_json.append(_compaction_v2_events(item)[-1]["response"])
    status, raw = session.post({"model": "gpt-6.1-sol", "input": "hi"}, path="/v1/responses", headers=CODEX_UA)
    assert status == 200 and json.loads(raw)["output"] == [item]
    events = _compaction_v2_events(item)
    ps.Upstream.next_sse.append("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())
    status, raw = session.post({"model": "gpt-6.1-sol", "input": "hi", "stream": True}, path="/v1/responses", headers=CODEX_UA)
    assert status == 200
    got = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: {")]
    final = [e for e in got if e["type"] == "response.completed"]
    assert final and final[0]["response"]["output"] == [item]
    # a tool-like unknown reply item is still withheld for Codex
    bad = {"type": "new_call", "call_id": "c9"}
    ps.Upstream.next_json.append(_compaction_v2_events(bad)[-1]["response"])
    status, raw = session.post({"model": "gpt-6.1-sol", "input": "hi"}, path="/v1/responses", headers=CODEX_UA)
    out = json.loads(raw)["output"]
    assert out[0]["type"] == "message" and "withheld" in out[0]["content"][0]["text"]


# The real failing compaction (captured 2026-11-12 by responses_item_diag from codex_vscode 0.167.0-alpha.4.1): the
# item's key set, and the event types the backend streams around it
REAL_CIPHER = "gAAAAABp" + "Q2xvc2VkQ29tcGFjdGlvblN0YXRl" * 40 + "=="
REAL_ITEM = {"type": "compaction", "id": "cmp_0a1b2c", "encrypted_content": REAL_CIPHER,
             "metadata": {"source": "remote_compaction", "version": 2},
             "internal_chat_message_metadata_passthrough": {"turn": 3, "kind": "summary"}}


def _real_events(added):
    base = {"id": "resp_real", "object": "response", "model": "gpt-6.1-sol"}
    return [
        {"type": "response.created", "sequence_number": 0, "response": {**base, "status": "in_progress", "output": []}},
        {"type": "response.in_progress", "sequence_number": 1, "response": {**base, "status": "in_progress", "output": []}},
        {"type": "response.output_item.added", "sequence_number": 2, "output_index": 0, "item": added},
        {"type": "response.compaction.compacting", "sequence_number": 3, "output_index": 0, "item_id": REAL_ITEM["id"]},
        {"type": "keepalive", "sequence_number": 4},
        {"type": "response.compaction.compacting", "sequence_number": 5, "output_index": 0, "item_id": REAL_ITEM["id"]},
        {"type": "response.metadata", "sequence_number": 6, "metadata": {"model_slug": "gpt-6.1-sol"}},
        {"type": "response.output_item.done", "sequence_number": 7, "output_index": 0, "item": REAL_ITEM},
        {"type": "response.completed", "sequence_number": 8,
         "response": {**base, "status": "completed", "output": [REAL_ITEM],
                      "usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12}}},
    ]


@pytest.mark.parametrize("cipher_in_added", [False, True])
def test_real_codex_compaction_stream_delivers_the_item_byte_identical(live, cipher_in_added):
    _, session, _ = live
    added = dict(REAL_ITEM) if cipher_in_added else {k: v for k, v in REAL_ITEM.items() if k != "encrypted_content"}
    events = _real_events(added)
    ps.Upstream.next_sse.append("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())
    status, raw = session.post(_compaction_v2_request(True), path="/v1/responses")
    assert status == 200
    got = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: {")]
    assert [e["item"] for e in got if e["type"] == "response.output_item.done"] == [REAL_ITEM]
    assert [e["response"]["output"] for e in got if e["type"] == "response.completed"] == [[REAL_ITEM]]
    assert [e["item"] for e in got if e["type"] == "response.output_item.added"] == [added]
    # the content-free progress events are forwarded; one carrying an unknown payload field is not
    types = [e["type"] for e in got]
    assert types.count("response.compaction.compacting") == 2 and types.count("keepalive") == 1
    assert "response.metadata" not in types
    assert [e["sequence_number"] for e in got] == list(range(len(got)))


def test_real_codex_compaction_whole_reply_is_byte_identical(live):
    _, session, _ = live
    ps.Upstream.next_json.append(_real_events(REAL_ITEM)[-1]["response"])
    status, raw = session.post(_compaction_v2_request(False), path="/v1/responses")
    assert status == 200
    assert json.loads(raw)["output"] == [REAL_ITEM]


def test_diagnostic_names_what_a_request_rewrite_changed(live, caplog):
    # rewritten=yes on the real capture: the line now says which field / item the proxy's scan changed (tokens only)
    _, session, _ = live
    caplog.set_level("WARNING", logger="cc_proxy")
    body = _compaction_v2_request(False)
    body["input"][0]["content"] = f"history {lc.AWS}"  # a secret in history: withheld before forwarding
    status, _ = session.post(body, path="/v1/responses")
    lines = _diag_lines(caplog)
    assert len(lines) == 1 and lc.AWS not in lines[0]
    if status == 200:
        assert "rewritten=yes:0.message" in lines[0], lines[0]
