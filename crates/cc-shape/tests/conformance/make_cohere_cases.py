"""Write the Cohere v2 chat conformance cases (tests/conformance/cohere_chat/*.json), P3.

Bodies follow the `cohere` / `cohere-ai` SDK request types and the public `/v2/chat` reference (read 2026-11-02):
messages by role (system, user, assistant, tool), content as a string or typed blocks (text, thinking, document),
assistant `tool_plan` / `tool_calls` (function.arguments a JSON string) / `citations`, top-level `documents` (string, or
an object with a `data` map) and `tools`. Expectations are written by hand from the slot rules in
`crates/cc-shape/src/cohere_chat.rs`'s module docs (the same rules as OpenAI chat plus the Cohere fields), not
recorded from the Rust code. Each case is {name, op, in, out}, as `make_cases.py` writes them.
Run: python -I crates/cc-shape/tests/conformance/make_cohere_cases.py
"""
import json
import pathlib
import re
import shutil

HERE = pathlib.Path(__file__).resolve().parent
GROUP = "cohere_chat"
CASES = []
C = "cohere_chat"


def S(path, role, source, text, typed=False, tool=False, mode="compress", inner=None):
    return {"path": path, "inner": inner, "role": role, "source": source, "typed": typed, "tool_input": tool,
            "mode": mode, "text": text}


def scan(path, role, source, text, typed=False, tool=False, inner=None):
    return S(path, role, source, text, typed, tool, "scan_only", inner)


def case(name, op, inp, out):
    CASES.append({"name": name, "op": op, "in": inp, "out": out})


def m(*path):
    return ["messages", *path]


# A tool-using RAG conversation as the cohere SDK sends it.
ARGS = '{"city": "Oslo", "units": "metric"}'
BODY = {
    "model": "command-a-03-2025",
    "stream": False,
    "messages": [
        {"role": "system", "content": "You answer from the documents."},
        {"role": "user", "content": [{"type": "text", "text": "What is the weather in Oslo?"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
        {"role": "assistant", "tool_plan": "I will look the weather up.",
         "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": ARGS}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "12 degrees and cloudy"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "It is cloudy."},
                                          {"type": "text", "text": "It is 12 degrees and cloudy."}]},
        {"role": "user", "content": "thanks, and tomorrow?"},
    ],
    "tools": [{"type": "function", "function": {"name": "get_weather", "description": "Weather for a city.",
                                                "parameters": {"type": "object", "properties": {
                                                    "city": {"type": "string", "description": "The city."}}}}}],
    "documents": ["Oslo is the capital of Norway.", {"id": "d2", "data": {"title": "Climate", "text": "Mild summers."}}],
}

case("request slots: messages, tool plan, arguments, documents and tool descriptions", "slots", {"family": C, "body": BODY}, [
    S(m(0, "content"), "system", "system", "You answer from the documents."),
    S(m(1, "content", 0, "text"), "user", "llm_call", "What is the weather in Oslo?", typed=True),
    scan(m(2, "tool_plan"), "assistant", "llm_call", "I will look the weather up."),
    scan(m(2, "tool_calls", 0, "function", "arguments"), "assistant", "llm_call", "Oslo", tool=True, inner=["city"]),
    scan(m(2, "tool_calls", 0, "function", "arguments"), "assistant", "llm_call", "metric", tool=True, inner=["units"]),
    S(m(3, "content"), "tool", "tool", "12 degrees and cloudy"),
    scan(m(4, "content", 0, "thinking"), "assistant", "llm_call", "It is cloudy."),
    S(m(4, "content", 1, "text"), "assistant", "llm_call", "It is 12 degrees and cloudy."),
    S(m(5, "content"), "user", "llm_call", "thanks, and tomorrow?", typed=True),
    scan(["documents", 0], "", "rag", "Oslo is the capital of Norway."),
    scan(["documents", 1, "data", "text"], "", "rag", "Mild summers."),
    scan(["documents", 1, "data", "title"], "", "rag", "Climate"),
    scan(["tools", 0, "function", "description"], "", "system", "Weather for a city."),
    scan(["tools", 0, "function", "parameters", "properties", "city", "description"], "", "system", "The city."),
])

case("compress slots are the message contents only", "compress_slots", {"family": C, "body": BODY}, [
    S(m(0, "content"), "system", "system", "You answer from the documents."),
    S(m(1, "content", 0, "text"), "user", "llm_call", "What is the weather in Oslo?", typed=True),
    S(m(3, "content"), "tool", "tool", "12 degrees and cloudy"),
    S(m(4, "content", 1, "text"), "assistant", "llm_call", "It is 12 degrees and cloudy."),
    S(m(5, "content"), "user", "llm_call", "thanks, and tomorrow?", typed=True),
])

case("moderation reads user text, tool output and assistant tool input", "moderation_pieces", {"family": C, "body": BODY}, [
    S(m(1, "content", 0, "text"), "user", "llm_call", "What is the weather in Oslo?", typed=True),
    scan(m(2, "tool_calls", 0, "function", "arguments"), "assistant", "llm_call", "Oslo", tool=True, inner=["city"]),
    scan(m(2, "tool_calls", 0, "function", "arguments"), "assistant", "llm_call", "metric", tool=True, inner=["units"]),
    S(m(3, "content"), "tool", "tool", "12 degrees and cloudy"),
    S(m(5, "content"), "user", "llm_call", "thanks, and tomorrow?", typed=True),
])

case("a tool message with document blocks: its data strings are retrieved text", "slots", {"family": C, "body": {
    "messages": [{"role": "tool", "tool_call_id": "c1", "content": [
        {"type": "document", "document": {"id": "x", "data": {"snippet": "alpha", "n": 3, "nested": {"k": "beta"}}}}]}]}},
     [scan(m(0, "content", 0, "document", "data", "nested", "k"), "tool", "rag", "beta"),
      scan(m(0, "content", 0, "document", "data", "snippet"), "tool", "rag", "alpha")])

case("a tool message answering a Task call is an agent result", "slots", {"family": C, "body": {"messages": [
    {"role": "assistant", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "Task", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "t1", "content": "done"}]}},
     [S(m(1, "content"), "tool", "agent", "done")])

case("citations of an echoed assistant message are scanned (text and cited sources)", "slots", {"family": C, "body": {"messages": [
    {"role": "assistant", "content": [{"type": "text", "text": "Oslo is in Norway."}], "citations": [
        {"start": 0, "end": 4, "text": "Oslo", "type": "TEXT_CONTENT", "sources": [
            {"type": "document", "id": "1", "document": {"id": "1", "snippet": "Oslo, Norway"}},
            {"type": "tool", "id": "t", "tool_output": {"city": "Oslo"}}]}]}]}},
     [S(m(0, "content", 0, "text"), "assistant", "llm_call", "Oslo is in Norway."),
      scan(m(0, "citations", 0, "text"), "assistant", "llm_call", "Oslo"),
      scan(m(0, "citations", 0, "sources", 0, "document", "id"), "assistant", "rag", "1"),
      scan(m(0, "citations", 0, "sources", 0, "document", "snippet"), "assistant", "rag", "Oslo, Norway"),
      scan(m(0, "citations", 0, "sources", 1, "tool_output", "city"), "assistant", "rag", "Oslo")])

case("empty strings, image blocks and a body of the wrong shape have no slots", "slots", {"family": C, "body": {
    "messages": [{"role": "user", "content": ""}, {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}]}], "documents": [""]}}, [])

case("not an object: no slots", "slots", {"family": C, "raw": "[1, 2]"}, [])

REPLY = {
    "id": "c-1", "finish_reason": "TOOL_CALL",
    "message": {"role": "assistant", "tool_plan": "I will look it up.",
                "content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "One moment."}],
                "tool_calls": [{"id": "call_9", "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city": "Bergen"}'}}],
                "citations": [{"start": 0, "end": 3, "text": "One", "type": "TEXT_CONTENT", "sources": []}]},
    "usage": {"billed_units": {"input_tokens": 12, "output_tokens": 7}, "tokens": {"input_tokens": 80, "output_tokens": 9}},
}


def r(path, text, tool=False, inner=None):
    return scan(path, "assistant", "llm_call", text, tool=tool, inner=inner)


case("reply slots: content blocks, plan, call arguments and citation text", "reply_slots", {"family": C, "reply": REPLY}, [
    r(["message", "content", 0, "thinking"], "hmm"),
    r(["message", "content", 1, "text"], "One moment."),
    r(["message", "tool_plan"], "I will look it up."),
    r(["message", "tool_calls", 0, "function", "arguments"], "Bergen", tool=True, inner=["city"]),
    r(["message", "citations", 0, "text"], "One"),
])

case("a reply with no message has no slots", "reply_slots", {"family": C, "reply": {"id": "x", "finish_reason": "ERROR"}}, [])

case("tool events: each call is a start, each tool message a result (never an error)", "tool_events", {"family": C, "body": BODY}, [
    {"kind": "start", "message": 2, "id": "call_1", "name": "get_weather", "input": {"city": "Oslo", "units": "metric"}},
    {"kind": "result", "message": 3, "id": "call_1", "is_error": False},
])

case("tool arguments that do not parse stay the raw string", "tool_events", {"family": C, "body": {"messages": [
    {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "f", "arguments": "{oops"}}]}]}},
     [{"kind": "start", "message": 0, "id": "a", "name": "f", "input": "{oops"}])

case("the conversation key is the first message that is not system", "conversation_key_input", {"family": C, "body": BODY},
     [{"type": "text", "text": "What is the weather in Oslo?"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}])

case("the conversation key of a body with no messages is empty", "conversation_key_input", {"family": C, "body": {}}, "")

case("a request ending with a user message starts a turn", "starts_turn", {"family": C, "body": BODY}, True)
case("a request ending with a tool result does not", "starts_turn", {"family": C, "body": {"messages": [
    {"role": "user", "content": "q"}, {"role": "assistant", "tool_calls": [{"id": "a", "type": "function",
     "function": {"name": "f", "arguments": "{}"}}]}, {"role": "tool", "tool_call_id": "a", "content": "r"}]}}, False)

case("the moderation notice becomes a text block of the last user message", "add_moderation_notice", {
    "family": C, "text": "NOTICE", "body": {"messages": [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "x"}]}},
     {"messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}, {"type": "text", "text": "NOTICE"}]},
                   {"role": "assistant", "content": "x"}]})

case("vault slots are every slot", "vault_slots", {"family": C, "body": {"messages": [
    {"role": "user", "content": "mail bob@example.com"}], "documents": ["doc"]}},
     [S(m(0, "content"), "user", "llm_call", "mail bob@example.com", typed=True),
      scan(["documents", 0], "", "rag", "doc")])


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:70]


def main():
    d = HERE / GROUP
    if d.exists():
        shutil.rmtree(d)
    d.mkdir()
    for i, c in enumerate(CASES, 1):
        (d / f"{i:02d}-{slug(c['name'])}.json").write_text(json.dumps(c, indent=1, ensure_ascii=False) + "\n",
                                                           encoding="utf-8", newline="\n")
    print(len(CASES), "cases")


if __name__ == "__main__":
    main()
