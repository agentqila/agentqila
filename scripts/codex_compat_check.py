"""Codex compatibility check (decision W20, docs/codex.md "Compatibility check").

Runs the installed Codex binary against an in-process AgentQila proxy (the harness of
python/tests/proxy_session.py) whose only upstream is a stub on 127.0.0.1, and reports which Responses item types the
proxy refused, forwarded or withheld under the Codex profile. Scenarios: a single turn; a second turn in the same
session (`codex exec resume --last`); a compaction replay (the item shapes of the two 2026-11-12 compaction reports);
and one probe per item type found in the Codex binary that the proxy does not know.

Never reads ~/.codex/auth.json and never talks to the internet: a throwaway CODEX_HOME holds a provider entry that
points at the proxy, the key is a dummy, and the stub is the only upstream. Exit code 0 only when nothing was
refused or withheld.

    python scripts/codex_compat_check.py [--codex PATH] [--no-codex] [--json]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "python" / "tests"

#: Item-type names met in Codex binaries so far (2026-11-12 reports), checked against the binary's strings.
CANDIDATES = ["configuration_update", "compaction", "compaction_summary", "context_compaction", "compaction_trigger",
              "tool_search_call", "tool_search_output", "agent_message", "ghost_snapshot", "local_shell_call",
              "local_shell_call_output", "custom_tool_call", "custom_tool_call_output", "web_search_call",
              "function_call", "function_call_output", "reasoning", "message", "image_generation_call",
              "user_message", "agent_reasoning", "turn_context", "item_reference", "mcp_tool_call"]
_TYPE_RE = re.compile(rb"(?<![a-z0-9_])([a-z][a-z0-9]*(?:_[a-z0-9]+)*_(?:call|call_output|output|message|update|summary|compaction|snapshot|trigger))(?![a-z0-9_])")
CODEX_UA = "codex_cli_rs/0.0.0 (compat check)"
DUMMY_KEY = "cc-compat-dummy-key-not-a-secret"


# ── report logic (tested without a Codex binary: python/tests/test_codex_compat_check.py) ───────────────────────────

def extract_item_types(blob: bytes, limit: int = 200) -> list:
    """Item-type-like names in a binary: every CANDIDATE present as a whole word, plus names shaped like an item type
    (`*_call`, `*_output`, `*_message`, `*_update`, ...). Sorted, at most `limit`."""
    found = set()
    for c in CANDIDATES:
        if re.search(rb"(?<![a-z0-9_])" + c.encode() + rb"(?![a-z0-9_])", blob):
            found.add(c)
    for m in _TYPE_RE.finditer(blob):
        name = m.group(1).decode()
        if 4 <= len(name) <= 40:
            found.add(name)
        if len(found) >= limit:
            break
    return sorted(found)[:limit]


def probe_item(kind: str) -> dict:
    """The probe shape of an item type: tool-like (`call_id`) for `*_call` / `*_output` names, as the real items are,
    else a text-bearing item."""
    if kind.endswith("_call") or kind.endswith("_output"):
        return {"type": kind, "call_id": "compat_probe"}
    return {"type": kind, "id": "compat_probe", "text": "compat probe"}


def delta(before: dict, after: dict, client: str = "codex") -> dict:
    """{action: sorted types} from two /__cc_status.unknown_items snapshots: rows of `client` whose count grew."""
    key = lambda r: (r.get("type"), r.get("direction"), r.get("action"), r.get("client"), r.get("client_version"))  # noqa: E731
    old = {key(r): r.get("count") or 0 for r in (before or {}).get("items") or []}
    out: dict = {"refused": set(), "forwarded": set(), "withheld": set()}
    for r in (after or {}).get("items") or []:
        if r.get("client") == client and (r.get("count") or 0) > old.get(key(r), 0) and r.get("action") in out:
            out[r["action"]].add(r.get("type"))
    return {k: sorted(v) for k, v in out.items()}


def summarise(rows: list) -> tuple:
    """(table text, exit code) for scenario rows `{scenario, status, refused, forwarded, withheld}`. Exit 0 only when no
    row refused or withheld anything and no scenario failed (status `error`)."""
    head = ("scenario", "result", "refused", "forwarded", "withheld")
    lines = [head] + [(r["scenario"], str(r.get("status")), ",".join(r.get("refused") or []) or "-",
                       ",".join(r.get("forwarded") or []) or "-", ",".join(r.get("withheld") or []) or "-") for r in rows]
    widths = [max(len(x[i]) for x in lines) for i in range(len(head))]
    text = "\n".join("  ".join(c.ljust(widths[i]) for i, c in enumerate(x)) for x in lines)
    bad = any(r.get("refused") or r.get("withheld") or r.get("status") == "error" or (str(r.get("status")).startswith("codex exit") and r.get("status") != "codex exit 0") for r in rows)
    return text, (1 if bad else 0)


# ── the harness ──────────────────────────────────────────────────────────────────────────────────────────────────

def _sse(text: str, rid: str) -> bytes:
    base = {"id": rid, "object": "response", "model": "gpt-compat", "status": "in_progress", "output": []}
    item = {"type": "message", "id": f"msg_{rid}", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}
    done = {**base, "status": "completed", "output": [item], "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}
    ev = [{"type": "response.created", "sequence_number": 0, "response": base},
          {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": {**item, "content": []}},
          {"type": "response.output_text.delta", "sequence_number": 2, "output_index": 0, "content_index": 0,
           "item_id": item["id"], "delta": text},
          {"type": "response.output_item.done", "sequence_number": 3, "output_index": 0, "item": item},
          {"type": "response.completed", "sequence_number": 4, "response": done}]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in ev).encode()


def _harness():
    sys.path.insert(0, str(TESTS))
    sys.path.insert(0, str(ROOT / "python"))
    import pytest  # noqa: F401  (MonkeyPatch outside a test run)
    from _pytest.monkeypatch import MonkeyPatch
    import proxy_session as ps
    from context_compiler.trace import TraceWriter
    os.environ.setdefault("CC_PROXY_NO_DB", "1")
    proxy = ps.load_proxy("cc_codex_compat_check")
    mp = MonkeyPatch()
    mp.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    session = ps.start(proxy, mp, TraceWriter(ps.Sink()))
    return ps, session, mp


def newest_codex() -> str | None:
    pats = os.path.expanduser(r"~\.vscode\extensions\openai.chatgpt-*\bin\windows-x86_64\codex.exe")
    found = sorted(glob.glob(pats), key=os.path.getmtime)
    return found[-1] if found else None


def _status(session) -> dict:
    st, raw = session.get("/__cc_status")
    return json.loads(raw).get("unknown_items") or {} if st == 200 else {}


def _run_codex(codex: str, home: str, port: int, args: list, timeout: int = 180) -> int:
    Path(home, "config.toml").write_text(
        'model = "gpt-compat"\nmodel_provider = "cccompat"\napproval_policy = "never"\nsandbox_mode = "read-only"\n\n'
        '[model_providers.cccompat]\nname = "cc compat"\n'
        f'base_url = "http://127.0.0.1:{port}/v1"\nenv_key = "CC_COMPAT_KEY"\nwire_api = "responses"\n', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI", "CODEX"))}
    env.update(CODEX_HOME=home, CC_COMPAT_KEY=DUMMY_KEY, HTTPS_PROXY="", HTTP_PROXY="", NO_PROXY="127.0.0.1,localhost")
    try:
        p = subprocess.run([codex, *args], cwd=home, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        return p.returncode
    except (OSError, subprocess.TimeoutExpired):
        return -1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--codex", help="the Codex binary (default: newest VS Code extension codex.exe)")
    ap.add_argument("--no-codex", action="store_true", help="only the replayed item shapes; no binary is run")
    ap.add_argument("--json", action="store_true", help="print the rows as JSON too")
    a = ap.parse_args(argv)
    codex = None if a.no_codex else (a.codex or newest_codex())
    ps, session, mp = _harness()
    port = session.addr[1]
    rows = []

    def scenario(name, fn):
        before = _status(session)
        try:
            status = fn()
        except Exception as e:  # noqa: BLE001 - reported, never raised
            status = f"error:{type(e).__name__}"
        d = delta(before, _status(session))
        rows.append({"scenario": name, "status": status, **d})

    def post(body, stream=False):
        if stream:
            ps.Upstream.next_sse.append(_sse("ok", "r_probe"))
        st, _ = session.post({**body, "stream": stream} if stream else body, path="/v1/responses",
                             headers={"User-Agent": CODEX_UA, "Authorization": f"Bearer {DUMMY_KEY}"})
        return st

    try:
        if codex:
            home = tempfile.mkdtemp(prefix="cc-codex-compat-")
            for i in range(40):
                ps.Upstream.next_sse.append(_sse("compat ok", f"r{i}"))
            scenario("single turn", lambda: f"codex exit {_run_codex(codex, home, port, ['exec', '--skip-git-repo-check', 'say ok'])}")
            scenario("second turn (resume)", lambda: f"codex exit {_run_codex(codex, home, port, ['exec', '--skip-git-repo-check', 'resume', '--last', 'again'])}")
        else:
            rows.append({"scenario": "codex binary", "status": "skipped", "refused": [], "forwarded": [], "withheld": []})

        # compaction: the request and reply shapes of the 2026-11-12 reports
        def compaction():
            body = {"model": "gpt-compat", "input": [{"role": "user", "content": "history"}, {"type": "compaction_trigger"},
                                                    {"type": "configuration_update", "reasoning": {"effort": "high"}}]}
            worst = 200
            for kind in ("compaction", "compaction_summary", "context_compaction"):
                item = {"type": kind, "id": "cmp_probe", "encrypted_content": "gAAAAABwcm9iZQ=="}
                ps.Upstream.next_json.append({"id": "r_cmp", "object": "response", "status": "completed", "output": [item]})
                st = post(body)
                worst = st if st != 200 else worst
            return worst
        scenario("compaction replay", compaction)

        kinds = []
        if codex:
            try:
                # only the known candidate names gate the exit code: the shape regex also matches pieces of
                # concatenated string tables (`essageagent_message`), which is noise, not an item type
                kinds = [k for k in extract_item_types(Path(codex).read_bytes()) if k in CANDIDATES]
            except OSError:
                kinds = []
        kinds = sorted(set(kinds) | {"tool_search_call", "tool_search_output", "agent_message"})

        def probes():
            from context_compiler import _core
            statuses = []
            for k in kinds:
                body = {"model": "gpt-compat", "input": [{"role": "user", "content": "probe"}, probe_item(k)]}
                _core.shape_unknown_items_scope("refuse", "", "")
                known = json.loads(_core.shape_try_slots("openai_responses", json.dumps(body))).get("ok")
                if not known:
                    statuses.append(post(body))
            return ",".join(sorted({str(s) for s in statuses})) or "200"
        scenario("binary item types", probes)
    finally:
        session.close()
        mp.undo()
    text, code = summarise(rows)
    print(f"codex: {codex or 'not run'}")
    print(text)
    if a.json:
        print(json.dumps(rows, indent=1))
    return code


if __name__ == "__main__":
    sys.exit(main())
