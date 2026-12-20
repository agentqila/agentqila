"""Write the Gemini conformance cases (tests/conformance/gemini/*.json), P1.

Bodies follow the `google-genai` / `@google/genai` request types and the public `generateContent` reference:
`contents[].parts[]` (text, inlineData, fileData, functionCall, functionResponse, executableCode,
codeExecutionResult, a `thought` text), `systemInstruction.parts[]`, `tools[].functionDeclarations[]`, and the reply's
`candidates[].content.parts[]`. Expectations are written by hand from the slot rules in `crates/cc-shape/src/gemini.rs`'s
module docs, not recorded from the Rust code. Each case is {name, op, in, out}, as `make_cases.py` writes them.
Run: python -I crates/cc-shape/tests/conformance/make_gemini_cases.py
"""
import json
import pathlib
import re
import shutil

HERE = pathlib.Path(__file__).resolve().parent
GROUP = "gemini"
CASES = []
G = "gemini"


def S(path, role, source, text, typed=False, tool=False, mode="compress"):
    return {"path": path, "inner": None, "role": role, "source": source, "typed": typed, "tool_input": tool,
            "mode": mode, "text": text}


def scan(path, role, source, text, typed=False, tool=False):
    return S(path, role, source, text, typed, tool, "scan_only")


def case(name, op, inp, out):
    CASES.append({"name": name, "op": op, "in": inp, "out": out})


def req(body, **extra):
    return {"family": G, "body": body, **extra}


BODY = {
    "systemInstruction": {"parts": [{"text": "You answer briefly."}]},
    "contents": [
        {"role": "user", "parts": [{"text": "What is the weather in Oslo?"},
                                   {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}]},
        {"role": "model", "parts": [{"text": "Let me look."},
                                    {"functionCall": {"id": "c1", "name": "get_weather",
                                                      "args": {"city": "Oslo", "units": "metric", "n": 3}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "get_weather",
                                                         "response": {"output": "12 degrees and cloudy"}}}]},
        {"role": "model", "parts": [{"text": "It is 12 degrees."}]},
        {"role": "user", "parts": [{"text": "thanks, and tomorrow?"}]},
    ],
    "tools": [{"functionDeclarations": [{"name": "get_weather", "description": "Weather for a city."}]}],
}

# a user text is typed; the model's text is llm_call but not typed
SLOTS = [
    S(["systemInstruction", "parts", 0, "text"], "system", "system", "You answer briefly."),
    S(["contents", 0, "parts", 0, "text"], "user", "llm_call", "What is the weather in Oslo?", typed=True),
    S(["contents", 1, "parts", 0, "text"], "assistant", "llm_call", "Let me look."),
    scan(["contents", 1, "parts", 1, "functionCall", "args", "city"], "assistant", "llm_call", "Oslo", tool=True),
    scan(["contents", 1, "parts", 1, "functionCall", "args", "units"], "assistant", "llm_call", "metric", tool=True),
    S(["contents", 2, "parts", 0, "functionResponse", "response", "output"], "tool", "tool", "12 degrees and cloudy"),
    S(["contents", 3, "parts", 0, "text"], "assistant", "llm_call", "It is 12 degrees."),
    S(["contents", 4, "parts", 0, "text"], "user", "llm_call", "thanks, and tomorrow?", typed=True),
    scan(["tools", 0, "functionDeclarations", 0, "description"], "", "system", "Weather for a city."),
]

case("request slots: system, texts, call arguments, function responses and tool descriptions, in body order",
     "slots", req(BODY), SLOTS)
case("compress slots are the system text, the texts and the function responses (never the call arguments)",
     "compress_slots", req(BODY), [s for s in SLOTS if s["mode"] == "compress"])
case("scan-only slots are the call arguments and the tool descriptions", "scan_only_slots", req(BODY),
     [s for s in SLOTS if s["mode"] == "scan_only"])
case("moderation reads user text, function responses and the model's call arguments", "moderation_pieces", req(BODY),
     [s for s in SLOTS if (s["role"] in ("user", "tool") and not s["tool_input"])
      or (s["role"] == "assistant" and s["tool_input"])])
case("vault slots are every slot", "vault_slots", req(BODY), SLOTS)

case("snake_case spellings are read the same", "slots", req({
    "system_instruction": {"parts": [{"text": "sys"}]},
    "contents": [{"role": "user", "parts": [{"text": "hello"}]},
                 {"role": "model", "parts": [{"function_call": {"name": "f", "args": {"q": "x"}}}]},
                 {"role": "user", "parts": [{"function_response": {"name": "f", "response": {"r": "y"}}}]}]}), [
    S(["system_instruction", "parts", 0, "text"], "system", "system", "sys"),
    S(["contents", 0, "parts", 0, "text"], "user", "llm_call", "hello", typed=True),
    scan(["contents", 1, "parts", 0, "function_call", "args", "q"], "assistant", "llm_call", "x", tool=True),
    S(["contents", 2, "parts", 0, "function_response", "response", "r"], "tool", "tool", "y"),
])

case("a thought text is scan only; code and its result are read; media is never read", "slots", req({
    "contents": [{"role": "model", "parts": [
        {"text": "thinking", "thought": True},
        {"executableCode": {"language": "PYTHON", "code": "print(1)"}},
        {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": "1"}},
        {"fileData": {"mimeType": "application/pdf", "fileUri": "gs://b/o"}}]}]}), [
    scan(["contents", 0, "parts", 0, "text"], "assistant", "llm_call", "thinking"),
    scan(["contents", 0, "parts", 1, "executableCode", "code"], "assistant", "llm_call", "print(1)", tool=True),
    scan(["contents", 0, "parts", 2, "codeExecutionResult", "output"], "tool", "tool", "1"),
])

case("a function response answering a Task call is an agent result", "slots", req({
    "contents": [{"role": "model", "parts": [{"functionCall": {"id": "t1", "name": "Task", "args": {}}}]},
                 {"role": "user", "parts": [{"functionResponse": {"id": "t1", "name": "Task",
                                                                  "response": {"result": "done"}}}]}]}), [
    S(["contents", 1, "parts", 0, "functionResponse", "response", "result"], "tool", "agent", "done"),
])

case("empty strings and media have no slots", "slots", req(
    {"contents": [{"role": "user", "parts": [{"text": ""}, {"inlineData": {"data": "AAAA"}}]}]}), [])
case("not an object: no slots", "slots", {"family": G, "raw": "[1, 2]"}, [])

REPLY = {"candidates": [
    {"content": {"role": "model", "parts": [
        {"text": "Here you go."}, {"text": "hmm", "thought": True},
        {"functionCall": {"id": "c9", "name": "lookup", "args": {"q": "weather", "n": 2}}},
        {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": "42"}}]}, "finishReason": "STOP", "index": 0},
    {"content": {"role": "model", "parts": [{"text": "Second."}]}, "index": 1}],
    "usageMetadata": {"promptTokenCount": 3}}
case("reply slots: every candidate's parts, all scan only; a result is never restored", "reply_slots",
     {"family": G, "reply": REPLY}, [
    scan(["candidates", 0, "content", "parts", 0, "text"], "assistant", "llm_call", "Here you go."),
    scan(["candidates", 0, "content", "parts", 1, "text"], "assistant", "llm_call", "hmm"),
    scan(["candidates", 0, "content", "parts", 2, "functionCall", "args", "q"], "assistant", "llm_call", "weather",
         tool=True),
    {**scan(["candidates", 0, "content", "parts", 3, "codeExecutionResult", "output"], "tool", "tool", "42"),
     "mode": "scan_no_restore"},
    scan(["candidates", 1, "content", "parts", 0, "text"], "assistant", "llm_call", "Second."),
])
case("a reply with no candidates has no slots", "reply_slots", {"family": G, "reply": {"usageMetadata": {}}}, [])

case("tool events: each functionCall part starts, each functionResponse part ends (never an error)", "tool_events",
     req(BODY), [
    {"kind": "start", "message": 1, "id": "c1", "name": "get_weather",
     "input": {"city": "Oslo", "units": "metric", "n": 3}},
    {"kind": "result", "message": 2, "id": "c1", "is_error": False},
])
case("the conversation key is the parts of the first content", "conversation_key_input", req(BODY),
     [{"text": "What is the weather in Oslo?"}, {"inlineData": {"data": "AAAA", "mimeType": "image/png"}}])
case("the conversation key of a body with no contents is empty", "conversation_key_input", req({"model": "x"}), "")
case("a request ending with a user text starts a turn", "starts_turn", req(BODY), True)
case("a request ending with a function response does not", "starts_turn", req({"contents": BODY["contents"][:3]}), False)
case("the moderation notice becomes a text part of the last user content", "add_moderation_notice",
     req({"contents": [{"role": "user", "parts": [{"text": "hello"}]}, {"role": "model", "parts": [{"text": "hi"}]}]},
         text="NOTICE"),
     {"contents": [{"role": "user", "parts": [{"text": "hello"}, {"text": "NOTICE"}]},
                   {"role": "model", "parts": [{"text": "hi"}]}]})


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
