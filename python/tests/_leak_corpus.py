"""Values that must never be stored or logged in clear (fake; credentials split so none sits whole in the source)."""
import json as _json

EMAIL = "alice@example.com"
SSN = "123-45-6789"
AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
GITHUB = "gh" + "p_" + "a1B2c3D4e5" * 3 + "a1B2c3"
PASSWORD = "supersecret" + "123"
CORPUS = [EMAIL, SSN, AWS, GITHUB, PASSWORD]
TEXT = f'Mail {EMAIL} ssn {SSN} aws {AWS} gh {GITHUB} and password = "{PASSWORD}" done'
PII_ONLY = f"write to {EMAIL} today"

# ---- C3 R3 Task 2: request secret and PII coverage of every text slot (CT6 / CT7) ----
# Each place is (name, family, path, build): `build(text)` is a request body with `text` in exactly one slot, and
# `at` (in COVERAGE_AT) says where, so a case can read that slot back from the forwarded body.
OAI_PATH, ANT_PATH = "/v1/chat/completions", "/v1/messages"


def _ant(**fields):
    return {"model": "claude-sonnet-4-5", "max_tokens": 64, **fields}


def _oai(*messages):
    return {"model": "gpt-4o", "messages": list(messages)}


def _args(text):
    return _json.dumps({"cmd": text, "n": 2}, separators=(",", ":"))


_GO = {"role": "user", "content": "go"}
PLACES = [
    ("anthropic list system", "anthropic", ["system", 0, "text"], lambda t: _ant(
        system=[{"type": "text", "text": t, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": "hi"}])),
    ("anthropic tool_result list text", "anthropic", ["messages", 2, "content", 0, "content", 0, "text"], lambda t: _ant(
        messages=[_GO, {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "a"}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                "content": [{"type": "text", "text": t}]}]}])),
    ("anthropic document text", "anthropic", ["messages", 0, "content", 0, "source", "data"], lambda t: _ant(
        messages=[{"role": "user", "content": [
            {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": t}},
            {"type": "text", "text": "summarise"}]}])),
    ("anthropic document content", "anthropic", ["messages", 0, "content", 0, "source", "content", 0, "text"], lambda t: _ant(
        messages=[{"role": "user", "content": [
            {"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": t}]}},
            {"type": "text", "text": "summarise"}]}])),
    ("anthropic document in a tool_result", "anthropic",
     ["messages", 2, "content", 0, "content", 0, "source", "data"], lambda t: _ant(
        messages=[_GO, {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Fetch", "input": {"u": "x"}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
                      {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": t}}]}]}])),
    ("anthropic tool_use input", "anthropic", ["messages", 1, "content", 0, "input", "command"], lambda t: _ant(
        messages=[_GO, {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                          "input": {"command": t, "n": 3}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}])),
    ("openai user string", "openai", ["messages", 0, "content"], lambda t: _oai({"role": "user", "content": t})),
    ("openai system string", "openai", ["messages", 0, "content"], lambda t: _oai(
        {"role": "system", "content": t}, {"role": "user", "content": "hi"})),
    ("openai developer part", "openai", ["messages", 0, "content", 0, "text"], lambda t: _oai(
        {"role": "developer", "content": [{"type": "text", "text": t}]}, {"role": "user", "content": "hi"})),
    ("openai user text part", "openai", ["messages", 0, "content", 0, "text"], lambda t: _oai(
        {"role": "user", "content": [{"type": "text", "text": t},
                                     {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}]})),
    ("openai assistant string", "openai", ["messages", 1, "content"], lambda t: _oai(
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": t}, {"role": "user", "content": "more"})),
    ("openai assistant refusal", "openai", ["messages", 1, "refusal"], lambda t: _oai(
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": None, "refusal": t},
        {"role": "user", "content": "more"})),
    ("openai tool_calls arguments", "openai", ["messages", 1, "tool_calls", 0, "function", "arguments", "cmd"],
     lambda t: _oai({"role": "user", "content": "hi"},
                    {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "run", "arguments": _args(t)}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": "ok"})),
    ("openai legacy function_call", "openai", ["messages", 1, "function_call", "arguments", "cmd"], lambda t: _oai(
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "function_call": {"name": "run", "arguments": _args(t)}},
        {"role": "function", "name": "run", "content": "ok"})),
    ("openai tool message", "openai", ["messages", 2, "content"], lambda t: _oai(
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "run", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": t})),
    # fix round 1 (I-3): search results, server tool results, document titles, tool descriptions, predictions,
    # refusal parts, custom tool calls
    ("anthropic search_result", "anthropic", ["messages", 0, "content", 0, "content", 0, "text"], lambda t: _ant(
        messages=[{"role": "user", "content": [
            {"type": "search_result", "source": "https://kb.example/a", "title": "KB",
             "content": [{"type": "text", "text": t}]}, {"type": "text", "text": "use it"}]}])),
    ("anthropic search_result in a tool_result", "anthropic",
     ["messages", 2, "content", 0, "content", 0, "content", 0, "text"], lambda t: _ant(
        messages=[_GO, {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Search", "input": {"q": "x"}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
                      {"type": "search_result", "source": "https://kb.example/b", "title": "B",
                       "content": [{"type": "text", "text": t}]}]}]}])),
    ("anthropic web_fetch_tool_result", "anthropic", ["messages", 1, "content", 0, "content", "content", "source", "data"],
     lambda t: _ant(messages=[_GO, {"role": "assistant", "content": [{"type": "web_fetch_tool_result", "tool_use_id": "s1",
                                                                       "content": {"type": "web_fetch_result", "url": "https://x.example",
                                                                                   "content": {"type": "document", "source": {
                                                                                       "type": "text", "media_type": "text/plain",
                                                                                       "data": t}}}}]},
                              {"role": "user", "content": "thanks"}])),
    ("anthropic code_execution_tool_result", "anthropic", ["messages", 1, "content", 0, "content", "stdout"],
     lambda t: _ant(messages=[_GO, {"role": "assistant", "content": [{"type": "code_execution_tool_result", "tool_use_id": "s2",
                                                                       "content": {"type": "code_execution_result", "stdout": t,
                                                                                   "stderr": "", "return_code": 0, "content": []}}]},
                              {"role": "user", "content": "thanks"}])),
    ("anthropic mcp_tool_result", "anthropic", ["messages", 1, "content", 0, "content", 0, "text"],
     lambda t: _ant(messages=[_GO, {"role": "assistant", "content": [{"type": "mcp_tool_result", "tool_use_id": "s3",
                                                                       "is_error": False, "content": [{"type": "text", "text": t}]}]},
                              {"role": "user", "content": "thanks"}])),
    ("anthropic document title", "anthropic", ["messages", 0, "content", 0, "title"], lambda t: _ant(
        messages=[{"role": "user", "content": [
            {"type": "document", "title": t, "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}},
            {"type": "text", "text": "read"}]}])),
    ("anthropic tool description", "anthropic", ["tools", 0, "description"], lambda t: _ant(
        tools=[{"name": "get", "description": t, "input_schema": {"type": "object"}}],
        messages=[{"role": "user", "content": "hi"}])),
    ("openai prediction", "openai", ["prediction", "content"], lambda t: {
        **_oai({"role": "user", "content": "edit"}), "prediction": {"type": "content", "content": t}}),
    ("openai refusal part", "openai", ["messages", 1, "content", 0, "refusal"], lambda t: _oai(
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": [{"type": "refusal", "refusal": t}]},
        {"role": "user", "content": "more"})),
    ("openai custom tool call", "openai", ["messages", 1, "tool_calls", 0, "custom", "input"], lambda t: _oai(
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "custom", "custom": {"name": "apply_patch", "input": t}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"})),
    ("openai tool description", "openai", ["tools", 0, "function", "description"], lambda t: {
        **_oai({"role": "user", "content": "hi"}),
        "tools": [{"type": "function", "function": {"name": "run", "description": t, "parameters": {"type": "object"}}}]}),
]
CONTENTS = {"secret": f"use {AWS} now", "pii": f"mail {EMAIL} today", "both": f"mail {EMAIL} with {AWS}",
            "neither": "all good here"}
COVERAGE_CASES = [{"id": f"{name} / {kind} / {mode}", "place": name, "family": family,
                   "path": OAI_PATH if family == "openai" else ANT_PATH, "at": at, "kind": kind, "mode": mode,
                   "text": CONTENTS[kind], "body": build(CONTENTS[kind])}
                  for name, family, at, build in PLACES for kind in CONTENTS for mode in ("block", "warn")]


def slot_text(body, at):
    """The text at `at` in a forwarded body (an `arguments` string is parsed on the way: `at` names its key)."""
    cur = body
    for part in at:
        if isinstance(cur, str):
            cur = _json.loads(cur)
        cur = cur[part]
    return cur


# ---- C3 R4 Task 3: the Responses request side (RM2; spec table 3.1) ----
# Same shape as PLACES, family "openai_responses", one place per scanned row of the slot table. Kept apart from PLACES
# so the chat and Anthropic corpora (and their counts) are untouched.
RESP_PATH = "/v1/responses"


def _resp(input_, **fields):
    return {"model": "gpt-4o", "input": input_, **fields}


def _u(text="hi"):
    return {"role": "user", "content": text}


def _item(item):
    return [_u("hi"), item, _u("more")]


RESPONSES_PLACES = [
    ("responses instructions", ["instructions"], lambda t: _resp("hi", instructions=t)),
    ("responses input string", ["input"], lambda t: _resp(t)),
    ("responses system message", ["input", 0, "content"], lambda t: _resp([{"role": "system", "content": t}, _u()])),
    ("responses developer part", ["input", 0, "content", 0, "text"], lambda t: _resp(
        [{"role": "developer", "content": [{"type": "input_text", "text": t}]}, _u()])),
    ("responses user text part", ["input", 0, "content", 0, "text"], lambda t: _resp(
        [{"role": "user", "content": [{"type": "input_text", "text": t},
                                      {"type": "input_image", "image_url": "https://example.test/a.png"}]}])),
    ("responses assistant string", ["input", 1, "content"],
     lambda t: _resp([_u(), {"role": "assistant", "content": t}, _u("more")])),
    ("responses assistant output_text", ["input", 1, "content", 0, "text"], lambda t: _resp(_item(
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": t, "annotations": []}]}))),
    ("responses assistant refusal", ["input", 1, "content", 0, "refusal"], lambda t: _resp(_item(
        {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": t}]}))),
    ("responses function_call arguments", ["input", 1, "arguments", "cmd"], lambda t: _resp(
        [_u(), {"type": "function_call", "call_id": "c1", "name": "run", "arguments": _args(t)},
         {"type": "function_call_output", "call_id": "c1", "output": "ok"}])),
    ("responses function_call_output string", ["input", 2, "output"], lambda t: _resp(
        [_u(), {"type": "function_call", "call_id": "c1", "name": "run", "arguments": "{}"},
         {"type": "function_call_output", "call_id": "c1", "output": t}])),
    ("responses function_call_output part", ["input", 2, "output", 0, "text"], lambda t: _resp(
        [_u(), {"type": "function_call", "call_id": "c1", "name": "run", "arguments": "{}"},
         {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": t}]}])),
    ("responses custom_tool_call input", ["input", 1, "input"], lambda t: _resp(
        [_u(), {"type": "custom_tool_call", "call_id": "c1", "name": "patch", "input": t},
         {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"}])),
    ("responses custom_tool_call_output", ["input", 2, "output"], lambda t: _resp(
        [_u(), {"type": "custom_tool_call", "call_id": "c1", "name": "patch", "input": "x"},
         {"type": "custom_tool_call_output", "call_id": "c1", "output": t}])),
    ("responses reasoning summary", ["input", 1, "summary", 0, "text"], lambda t: _resp(_item(
        {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": t}]}))),
    ("responses web_search query", ["input", 1, "action", "query"], lambda t: _resp(_item(
        {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": t}}))),
    ("responses web_search find pattern", ["input", 1, "action", "pattern"], lambda t: _resp(_item(
        {"type": "web_search_call", "id": "ws_2", "status": "completed",
         "action": {"type": "find_in_page", "url": "https://example.test", "pattern": t}}))),
    ("responses file_search query", ["input", 1, "queries", 0], lambda t: _resp(_item(
        {"type": "file_search_call", "id": "fs_1", "status": "completed", "queries": [t]}))),
    ("responses file_search result", ["input", 1, "results", 0, "text"], lambda t: _resp(_item(
        {"type": "file_search_call", "id": "fs_1", "status": "completed", "queries": ["q"],
         "results": [{"file_id": "f", "text": t}]}))),
    ("responses code_interpreter code", ["input", 1, "code"], lambda t: _resp(_item(
        {"type": "code_interpreter_call", "id": "ci_1", "container_id": "c", "code": t, "outputs": [],
         "status": "completed"}))),
    ("responses code_interpreter logs", ["input", 1, "outputs", 0, "logs"], lambda t: _resp(_item(
        {"type": "code_interpreter_call", "id": "ci_1", "container_id": "c", "code": "x", "status": "completed",
         "outputs": [{"type": "logs", "logs": t}]}))),
    ("responses computer_call text", ["input", 1, "action", "text"], lambda t: _resp(_item(
        {"type": "computer_call", "id": "cu_1", "call_id": "c3", "status": "completed",
         "action": {"type": "type", "text": t}, "pending_safety_checks": []}))),
    ("responses computer_call safety message", ["input", 1, "pending_safety_checks", 0, "message"],
     lambda t: _resp(_item(
         {"type": "computer_call", "id": "cu_1", "call_id": "c3", "status": "completed",
          "action": {"type": "click", "x": 1, "y": 2},
          "pending_safety_checks": [{"id": "sc", "code": "k", "message": t}]}))),
    ("responses local_shell command", ["input", 1, "action", "command", 0], lambda t: _resp(_item(
        {"type": "local_shell_call", "id": "ls_1", "call_id": "c4", "status": "completed",
         "action": {"type": "exec", "command": [t], "env": {}}}))),
    ("responses shell_call command", ["input", 1, "action", "commands", 0], lambda t: _resp(_item(
        {"type": "shell_call", "id": "sh_1", "call_id": "c5", "status": "completed", "action": {"commands": [t]}}))),
    ("responses apply_patch diff", ["input", 1, "operation", "diff"], lambda t: _resp(_item(
        {"type": "apply_patch_call", "id": "ap_1", "call_id": "c6", "status": "completed",
         "operation": {"type": "update_file", "path": "a.txt", "diff": t}}))),
    ("responses local_shell_call_output", ["input", 1, "output"], lambda t: _resp(_item(
        {"type": "local_shell_call_output", "id": "lo_1", "output": t}))),
    ("responses apply_patch_call_output", ["input", 1, "output"], lambda t: _resp(_item(
        {"type": "apply_patch_call_output", "id": "ao_1", "call_id": "c6", "status": "completed", "output": t}))),
    ("responses mcp_list_tools description", ["input", 1, "tools", 0, "description"], lambda t: _resp(_item(
        {"type": "mcp_list_tools", "id": "ml_1", "server_label": "s",
         "tools": [{"name": "t", "description": t, "input_schema": {"type": "object"}}]}))),
    ("responses mcp_list_tools error", ["input", 1, "error"], lambda t: _resp(_item(
        {"type": "mcp_list_tools", "id": "ml_1", "server_label": "s", "tools": [], "error": t}))),
    ("responses mcp_call arguments", ["input", 1, "arguments", "cmd"], lambda t: _resp(_item(
        {"type": "mcp_call", "id": "mc_1", "server_label": "s", "name": "t", "arguments": _args(t)}))),
    ("responses mcp_call output", ["input", 1, "output"], lambda t: _resp(_item(
        {"type": "mcp_call", "id": "mc_1", "server_label": "s", "name": "t", "arguments": "{}", "output": t}))),
    ("responses mcp_call error", ["input", 1, "error"], lambda t: _resp(_item(
        {"type": "mcp_call", "id": "mc_1", "server_label": "s", "name": "t", "arguments": "{}", "error": t}))),
    ("responses mcp_approval_request arguments", ["input", 1, "arguments", "cmd"], lambda t: _resp(_item(
        {"type": "mcp_approval_request", "id": "mr_1", "server_label": "s", "name": "t", "arguments": _args(t)}))),
    ("responses mcp_approval_response reason", ["input", 1, "reason"], lambda t: _resp(_item(
        {"type": "mcp_approval_response", "approval_request_id": "mr_1", "approve": True, "reason": t}))),
    ("responses image_generation revised_prompt", ["input", 1, "revised_prompt"], lambda t: _resp(_item(
        {"type": "image_generation_call", "id": "ig_1", "status": "completed", "result": "iVBORw0=",
         "revised_prompt": t}))),
    ("responses prompt variable", ["prompt", "variables", "name"], lambda t: _resp(
        "hi", prompt={"id": "pmpt_1", "version": "1", "variables": {"name": t}})),
    ("responses prompt variable part", ["prompt", "variables", "doc", "text"], lambda t: _resp(
        "hi", prompt={"id": "pmpt_1", "variables": {"doc": {"type": "input_text", "text": t}}})),
    ("responses metadata", ["metadata", "k"], lambda t: _resp("hi", metadata={"k": t})),
]
RESPONSES_CASES = [{"id": f"{name} / {kind} / {mode}", "place": name, "family": "openai_responses", "path": RESP_PATH,
                    "at": at, "kind": kind, "mode": mode, "text": CONTENTS[kind], "body": build(CONTENTS[kind])}
                   for name, at, build in RESPONSES_PLACES for kind in CONTENTS for mode in ("block", "warn")]
#: The Conversations writes (C3 R4 Task 12 / 13): every string position of a write is a slot (an item's text, a
#: `metadata` value) or refused; (name, slot path, body builder, path).
CONVERSATION_PLACES = [
    ("conversation create item text", ["items", 0, "content"],
     lambda t: {"items": [{"type": "message", "role": "user", "content": t}]}, "/v1/conversations"),
    ("conversation create metadata", ["metadata", "topic"],
     lambda t: {"items": [], "metadata": {"topic": t}}, "/v1/conversations"),
    ("conversation add item part", ["items", 0, "content", 0, "text"],
     lambda t: {"items": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]}]},
     "/v1/conversations/conv_1/items"),
    ("conversation update metadata", ["metadata", "topic"], lambda t: {"metadata": {"topic": t}},
     "/v1/conversations/conv_1"),
]
RESPONSES_CASES += [{"id": f"{name} / {kind} / {mode}", "place": name, "family": "openai_responses", "path": path,
                     "at": at, "kind": kind, "mode": mode, "text": CONTENTS[kind], "body": build(CONTENTS[kind])}
                    for name, at, build, path in CONVERSATION_PLACES for kind in CONTENTS for mode in ("block", "warn")]
