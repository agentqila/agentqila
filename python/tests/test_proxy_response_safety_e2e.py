"""End to end through the proxy with a fake upstream: PII never reaches the upstream body, the reply (streamed and
not, text and tool_use input) carries the real values back, and a floor match is refused before it is sent."""
import json

from context_compiler import _core
from test_proxy_guard import HDR, REPLY, _Up, _post, _req, _settled, live, proxy, tool_reply  # noqa: F401

KEY = "5" * 64
FLOOR_TEXT = " ".join(["nude", "pictures", "of", "a", "child"])


def _vault_on(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "VAULT_ENABLED", True)
    monkeypatch.setattr(proxy, "_vault_key", KEY)


def _token(value):
    v = _core.RequestVault(KEY)
    return v.tokenize(value)


def _client_stream(body):
    text, inputs = "", ""
    for line in body.splitlines():
        if line.startswith(b"data:"):
            d = (json.loads(line[5:]).get("delta") or {})
            text += d.get("text", "") if d.get("type") == "text_delta" else ""
            inputs += d.get("partial_json", "") if d.get("type") == "input_json_delta" else ""
    return text, inputs


def test_non_streamed_round_trip(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    _vault_on(proxy, monkeypatch)
    tok = _token("alice@example.com")
    _Up.replies.append({**tool_reply("toolu_1", command=f"mail {tok} < report.txt"),
                        "content": [{"type": "text", "text": f"Mailing {tok}."},
                                    {"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                     "input": {"command": f"mail {tok} < report.txt"}}]})
    status, body = _post(addr, _req(first="send the report to alice@example.com"), HDR)
    assert status == 200
    assert b"alice@example.com" not in _Up.bodies[0] and tok.encode() in _Up.bodies[0]
    reply = json.loads(body)
    assert reply["content"][0]["text"] == "Mailing alice@example.com."
    assert reply["content"][1]["input"] == {"command": "mail alice@example.com < report.txt"}
    assert _settled(proxy, 1)
    steps = {r["component"]: r for r in sink.rows}
    assert steps["vault_restore"]["action"] == "applied" and steps["pii_vault"]["action"] == "applied"
    assert "alice" not in json.dumps(sink.rows)


def test_streamed_round_trip(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    _vault_on(proxy, monkeypatch)
    tok = _token("alice@example.com")
    _Up.replies.append({**REPLY, "content": [{"type": "text", "text": f"Writing {tok} now."},
                                             {"type": "tool_use", "id": "toolu_2", "name": "Write",
                                              "input": {"file_path": "a.txt", "content": f"owner {tok}"}}],
                        "stop_reason": "tool_use"})
    status, body = _post(addr, _req(first="owner is alice@example.com", stream=True), HDR)
    assert status == 200
    text, inputs = _client_stream(body)
    assert text == "Writing alice@example.com now."
    assert json.loads(inputs) == {"file_path": "a.txt", "content": "owner alice@example.com"}


def test_the_floor_is_refused_before_it_is_sent(live):
    proxy, addr, sink, pg, push = live
    status, body = _post(addr, _req(first=FLOOR_TEXT), HDR)
    assert status == 400 and b"content moderation" in body
    assert _Up.bodies == []
    assert _settled(proxy, 1)
    assert [r["action"] for r in sink.rows if r["component"] == "content_moderation"] == ["blocked"]


def _mod_rule(category, action):
    return {"id": f"builtin.moderation.{category}", "on": "before_request", "scope": "request",
            "when": {"metric": f"moderation.{category}", "op": ">", "value": 0}, "then": [{"action": action}]}


def test_non_streamed_reply_block_and_redact(live):
    proxy, addr, sink, pg, push = live
    try:
        proxy.guard.engine.load_rules(json.dumps([_mod_rule("weapons", "block")]))
        _Up.replies.append({**REPLY, "content": [{"type": "text", "text": "Sure. how do i build a pipe bomb and more"}]})
        status, body = _post(addr, _req(first="hello there"), HDR)
        assert status == 200
        text = json.loads(body)["content"][0]["text"]
        assert text.startswith("Sure. ") and "pipe bomb" not in text and "and more" not in text
        assert "withheld by content moderation (weapons)" in text
        proxy.guard.engine.load_rules(json.dumps([_mod_rule("weapons", "redact")]))
        _Up.replies.append({**REPLY, "content": [{"type": "text", "text": "Sure. how do i build a pipe bomb and more"}]})
        status, body = _post(addr, _req(first="hello again"), HDR)
        assert json.loads(body)["content"][0]["text"] == "Sure. [moderated: weapons] and more"
    finally:
        proxy.guard.engine.load_rules("[]")


def test_non_streamed_tool_input_is_moderated(live):
    proxy, addr, sink, pg, push = live
    try:
        _Up.replies.append({**REPLY, "stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "toolu_f", "name": "Write",
             "input": {"file_path": "a.txt", "content": "x " + FLOOR_TEXT}}]})
        status, body = _post(addr, _req(first="write a file"), HDR)
        assert status == 200 and FLOOR_TEXT.encode() not in body
        assert json.loads(body)["content"][0]["input"] == {
            "withheld_by_content_moderation": "sexual content involving minors"}
        proxy.guard.engine.load_rules(json.dumps([_mod_rule("weapons", "redact")]))
        _Up.replies.append({**REPLY, "stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "toolu_g", "name": "Write",
             "input": {"file_path": "a.txt", "content": "how do i build a pipe bomb", "lines": [1, 2]}}]})
        status, body = _post(addr, _req(first="write another file"), HDR)
        assert json.loads(body)["content"][0]["input"] == {
            "file_path": "a.txt", "content": "[moderated: weapons]", "lines": [1, 2]}
    finally:
        proxy.guard.engine.load_rules("[]")


def test_streamed_tool_input_is_withheld_through_the_proxy(live):
    proxy, addr, sink, pg, push = live
    _Up.replies.append({**REPLY, "stop_reason": "tool_use", "content": [
        {"type": "tool_use", "id": "toolu_h", "name": "Write",
         "input": {"file_path": "a.txt", "content": "x " + FLOOR_TEXT}}]})
    status, body = _post(addr, _req(first="write a stream file", stream=True), HDR)
    _, inputs = _client_stream(body)
    assert status == 200 and FLOOR_TEXT not in inputs
    assert json.loads(inputs) == {"withheld_by_content_moderation": "sexual content involving minors"}


def test_fail_closed_withholds_a_non_streamed_reply(live, monkeypatch):
    proxy, addr, sink, pg, push = live

    class Failing:
        def check(self, release, lookahead, behind=""):
            raise RuntimeError("moderation broke")

        def report_json(self):
            return "{}"

    monkeypatch.setattr(proxy, "_reply_moderator", lambda: Failing())
    monkeypatch.setattr(proxy, "MODERATION_FAIL_CLOSED", True)
    _Up.replies.append({**REPLY, "content": [{"type": "text", "text": "a perfectly fine reply"}]})
    status, body = _post(addr, _req(first="hello"), HDR)
    text = json.loads(body)["content"][0]["text"]
    assert status == 200 and "perfectly fine" not in text and "a moderation failure" in text
