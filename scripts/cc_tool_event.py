#!/usr/bin/env python3
"""Report that a tool ran to the AgentQila dashboard (docs/client-tool-events.md). Thin adapter, no policy.

Hook mode (no --tool): reads a hook payload on stdin and sends only: client, session id, tool_use_id, tool name,
phase and, for a shell tool, the command CLASS (for example `git status`), never the command text, tool input or
tool output. The server validates everything again in Rust.
  --client claude_code (default) and --client codex: the Claude-shaped payload (PreToolUse, PostToolUse,
      PostToolUseFailure; Codex has no failure event).
  --client cursor: Cursor's camelCase events (preToolUse, postToolUse, postToolUseFailure, beforeShellExecution,
      afterShellExecution). For the permission events (preToolUse, beforeShellExecution) it prints
      {"permission":"allow"} because Cursor blocks a permission hook whose output is not valid JSON; the report
      never denies anything.

Generic mode: `--client NAME --tool T --phase P [--duration-ms N] [--tool-use-id ID] [--session-id ID]
[--command-class C]` for any other tool (shell wrappers).

Environment: CC_DASHBOARD_URL (default http://127.0.0.1:8741), CC_DASHBOARD_PUSH_TOKEN (not needed on a loopback
dashboard in local mode), CC_TOOL_EVENT_DEBUG=1 prints the failure reason to stderr.

Best effort: a short timeout, every error swallowed, always exit 0. It never blocks or fails the tool.
Standard library only.
"""
import json
import os
import re
import sys
import time
import urllib.request

PHASES = {"PreToolUse": "started", "PostToolUse": "succeeded", "PostToolUseFailure": "failed"}
CURSOR_PHASES = {"preToolUse": "started", "postToolUse": "succeeded", "postToolUseFailure": "failed",
                 "beforeShellExecution": "started", "afterShellExecution": "succeeded"}
CURSOR_PERMISSION_EVENTS = ("preToolUse", "beforeShellExecution")
HOOK_CLIENTS = ("claude_code", "codex", "cursor")
TIMEOUT_S = 2.0
_VERSION_RE = re.compile(r"^[A-Za-z0-9.+-]{1,32}$")


def _arg(argv, name):
    """`--name value` or `--name=value` from argv, else None."""
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a[len(name) + 1:]
    return None


def command_class(command):
    """The command's class from the Rust core when importable, else '' (the tool name alone is sent)."""
    try:
        from context_compiler import _core
        return _core.telemetry_command_class(command)
    except Exception:
        return ""


def from_hook(payload, client="claude_code"):
    """The allowed fields of one Claude Code or Codex hook payload (same shape); None when it is not a tool hook."""
    phase = PHASES.get(payload.get("hook_event_name"))
    tool = payload.get("tool_name")
    if not phase or not isinstance(tool, str) or not tool:
        return None
    rec = {"client": client, "tool": tool, "phase": phase}
    for src, dst in (("session_id", "session_id"), ("tool_use_id", "tool_use_id")):
        if isinstance(payload.get(src), str):
            rec[dst] = payload[src]
    if tool == "Bash":
        tin = payload.get("tool_input")
        cmd = tin.get("command") if isinstance(tin, dict) else None
        cls = command_class(cmd) if isinstance(cmd, str) else ""
        if cls:
            rec["command_class"] = cls
    return rec


def from_cursor_hook(payload):
    """The allowed fields of one Cursor hook payload; None when it is not a tool or shell event.

    Only names, ids, the phase, a duration and the command CLASS are read. command, tool_input, tool_output,
    output, cwd, file paths and error_message are never copied."""
    event = payload.get("hook_event_name")
    phase = CURSOR_PHASES.get(event)
    if not phase:
        return None
    shell = event in ("beforeShellExecution", "afterShellExecution")
    tool = "shell" if shell else payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return None
    if event == "postToolUseFailure":
        if payload.get("is_interrupt") is True:
            phase = "interrupted"
        elif payload.get("failure_type") == "permission_denied":
            phase = "denied"
    rec = {"client": "cursor", "tool": tool, "phase": phase}
    # Tool events carry conversation_id; session_id exists only on sessionStart/sessionEnd.
    for src in ("conversation_id", "session_id"):
        if isinstance(payload.get(src), str) and payload[src]:
            rec["session_id"] = payload[src]
            break
    if not shell and isinstance(payload.get("tool_use_id"), str):
        rec["tool_use_id"] = payload["tool_use_id"]
    v = payload.get("cursor_version")
    if isinstance(v, str) and _VERSION_RE.match(v):
        rec["client_version"] = v
    d = payload.get("duration")
    if isinstance(d, (int, float)) and not isinstance(d, bool) and 0 <= d <= 86400000:
        rec["duration_ms"] = int(d)
    if shell or tool == "Shell":
        tin = payload.get("tool_input")
        cmd = tin.get("command") if isinstance(tin, dict) else payload.get("command")
        cls = command_class(cmd) if isinstance(cmd, str) else ""
        if cls:
            rec["command_class"] = cls
    return rec


def from_flags(argv):
    """The record named by the generic flags; None when --client, --tool or --phase is missing."""
    client, tool, phase = _arg(argv, "--client"), _arg(argv, "--tool"), _arg(argv, "--phase")
    if not (client and tool and phase):
        return None
    rec = {"client": client, "tool": tool, "phase": phase}
    for flag, key in (("--tool-use-id", "tool_use_id"), ("--session-id", "session_id"),
                      ("--command-class", "command_class"), ("--client-version", "client_version")):
        v = _arg(argv, flag)
        if v:
            rec[key] = v
    d = _arg(argv, "--duration-ms")
    if d is not None:
        rec["duration_ms"] = int(d)
    return rec


def send(rec, env=None):
    """POST one record; returns the HTTP status. Raises on any failure (main swallows it)."""
    env = os.environ if env is None else env
    url = (env.get("CC_DASHBOARD_URL") or "http://127.0.0.1:8741").rstrip("/") + "/api/client-tool-events"
    headers = {"Content-Type": "application/json"}
    token = env.get("CC_DASHBOARD_PUSH_TOKEN") or ""
    if token:
        headers["Authorization"] = "Bearer " + token
    rec = {**rec, "ts_ms": int(time.time() * 1000)}
    req = urllib.request.Request(url, data=json.dumps(rec).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return r.status


def main(argv=None, stdin=None):
    argv = sys.argv[1:] if argv is None else argv
    allow = False
    try:
        rec = from_flags(argv)
        if rec is None and "--tool" not in argv:
            raw = (stdin or sys.stdin).read()
            payload = json.loads(raw) if raw.strip() else {}
            client = _arg(argv, "--client") or "claude_code"
            if not isinstance(payload, dict) or client not in HOOK_CLIENTS:
                rec = None
            elif client == "cursor":
                allow = payload.get("hook_event_name") in CURSOR_PERMISSION_EVENTS
                rec = from_cursor_hook(payload)
            else:
                rec = from_hook(payload, client)
        if rec is not None:
            send(rec)
    except Exception as e:
        if os.environ.get("CC_TOOL_EVENT_DEBUG") == "1":
            print("cc_tool_event: %s" % type(e).__name__, file=sys.stderr)
    if allow:
        print('{"permission":"allow"}')
    return 0


if __name__ == "__main__":
    main()
    sys.exit(0)
