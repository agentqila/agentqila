# Client-reported tool events

The proxy only infers what happened to a tool call from the `tool_result` the client sends on its **next** request
(`tool_decisions.py`, table `cc_tool_decisions`). If a tool runs and no later request passes through the proxy, or a
client does not route through the proxy at all, nothing is recorded. This is a second, independent channel: the
machine itself says "this tool ran". Purpose: **audit and gap checking**. It is best effort and **not signed**: any
caller holding the push token (or any process on a loopback dashboard in local mode) can post a record, so it is
evidence for gap checking, not proof.

Clients with no hook or wrapper support remain **inference-only**: they appear in `cc_tool_decisions` when they route
through the proxy and nowhere else.

## The record

Validated in Rust (`crates/cc-telemetry/src/client_event.rs`, reached through
`_core.telemetry_client_event_validate`). Content free. Any other field (`command`, `args`, `path`, `output`,
`tool_input`, `cwd`, ...) makes the record **rejected**, not silently dropped.

| Field | Required | Rule |
|---|---|---|
| `client` | yes | `claude_code`, `codex`, `cursor` or `other` |
| `client_version` | no | up to 32 characters of `A-Za-z0-9.-+` |
| `session_id` | no | the client's own id, up to 128 characters, no whitespace. **Stored only as a digest** (`s_` + 16 hex of SHA-256), never raw |
| `tool_use_id` | no | up to 64 characters of `A-Za-z0-9_-:.`; the join key for the gap check |
| `tool` | yes | up to 128 characters, stored through the telemetry tool bound: a built-in tool name, `mcp:<server>` or `other` |
| `command_class` | no | one of the telemetry command classes (`git status`, `pytest`, `other`, ...); only for a shell tool (`Bash`, `shell`, `local_shell`). Never the command text |
| `phase` | yes | `started`, `succeeded`, `failed`, `denied`, `interrupted` |
| `duration_ms` | no | integer 0 to 86 400 000 |
| `ts_ms` | no | client time, unix milliseconds; used only when within a day of the receive time |

These records go to the local database only. They are not part of the OpenTelemetry export, so the export data sheet
(`docs/telemetry-datasheet.md`) is unchanged.

## Endpoints

`POST /api/client-tool-events`: one record (an object) or a batch (an array of at most 50). Body limit 64 KB.
Permission `push`, the same as `/api/push`:

- local mode on loopback: no token needed;
- otherwise `Authorization: Bearer <CC_DASHBOARD_PUSH_TOKEN>` (the admin API key and admin accounts also work);
- the dashboard's per-address rate limit applies (`CC_DASHBOARD_RATE_LIMIT_PER_MIN`, default 5000): each tool call
  sends up to two requests, so raise it for a busy shared dashboard.

Answer: `{"ok": true, "stored": n, "rejected": m, "errors": [{"index", "error"}]}`. Errors name the field, never the
value. In shared mode the push token has no workspace, so rows are stored under `ws_default`.

`GET /api/client-tool-events/gap?since=<ISO time>` (permission `read`, default one day, at most 30): the gap check.
It joins `cc_client_tool_events` with `cc_tool_decisions` on `tool_use_id` over `[since, now - 10 min]` (the grace
window: the proxy sees a result only on the client's next request) and returns ids only:

- `both`: reported by the client and seen by the proxy;
- `client_only`: reported by the client, the proxy missed it;
- `proxy_only`: seen by the proxy, the client did not report it;
- `client_events_without_id`: client events with no `tool_use_id`, which cannot be joined.

Each list is `{count, ids (up to 200), truncated}`; counts are exact. The join is on `tool_use_id` alone because the
client's session id is not the proxy's conversation key. There is no dashboard page for it yet: API only.

## Claude Code

The adapter is `scripts/cc_tool_event.py` (standard library only; reads the hook JSON on stdin, sends only client,
session id, tool_use_id, tool name, phase and, for Bash, the command class when the AgentQila core is
importable; always exits 0 within a 2 second timeout; `CC_TOOL_EVENT_DEBUG=1` prints the failure reason).
Environment: `CC_DASHBOARD_URL` (default `http://127.0.0.1:8741`), `CC_DASHBOARD_PUSH_TOKEN` (not needed on a
loopback dashboard in local mode).

Copy-paste block for `~/.claude/settings.json` (merge into any existing `hooks` object; not applied for you). Use the
real path of this checkout:

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python C:/contextcompiler/scripts/cc_tool_event.py" } ] }
    ],
    "PostToolUse": [
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python C:/contextcompiler/scripts/cc_tool_event.py" } ] }
    ],
    "PostToolUseFailure": [
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python C:/contextcompiler/scripts/cc_tool_event.py" } ] }
    ]
  }
}
```

Use the Python that has `context-compiler` installed (for example the project's venv) if you want the command
class; with any other Python the record carries the tool name only. `PermissionDenied` or interrupt handling is not
mapped: a tool the user refused ends as a `started` record with no later phase, and the proxy's own inference
records the refusal.

## Codex and Cursor (verified 2026-11-17)

Both blocks below were **verified on 2026-11-17** against the official pages named per claim. Nothing was applied to
any real config. The adapter takes `--client codex` or `--client cursor` in hook mode (no `--tool`).

### Codex

Sources (read 2026-11-17): hooks reference https://learn.chatgpt.com/docs/hooks (`https://developers.openai.com/codex/hooks`
redirects there, 308) and config reference https://learn.chatgpt.com/docs/config-file/config-advanced
(`https://developers.openai.com/codex/config-advanced` redirects there). No Codex version number is stated on the
pages, so "verified against the pages as of that date". Third-party guides say tool hooks landed around v0.117.0; that
is **not from official docs** and is unconfirmed.

Verified (hooks page):
- Hooks come from `hooks.json` or inline `[[hooks.EventName]]` tables in `config.toml`, at `~/.codex/hooks.json`,
  `~/.codex/config.toml`, `<repo>/.codex/hooks.json`, `<repo>/.codex/config.toml`. Project-local hooks load only when the
  project `.codex/` layer is trusted. Use one form per layer (both loads with a warning).
- Events: `SessionStart`, `SessionEnd`, `SubagentStart`, `SubagentStop`, `PreToolUse`, `PermissionRequest`,
  `PostToolUse`, `PreModelRequest`, `PostModelRequest`, `PreCompact`, `PostCompact`, `UserPromptSubmit`, `Stop`,
  `Interrupt`. **There is no tool-failure event**: a failed tool is reported by `PostToolUse` too, so the adapter
  cannot tell `failed` from `succeeded` for Codex. It also has no denied or interrupted mapping.
- Each command hook gets one JSON object on stdin with `session_id`, `transcript_path`, `cwd`, `hook_event_name`,
  `model`, and (turn scoped) `turn_id`. `PreToolUse`/`PostToolUse` add `tool_name` (for example `Bash`,
  `apply_patch`, `mcp__fs__read`), `tool_use_id`, `tool_input` and, for `PostToolUse`, `tool_response`. This is the
  same shape the Claude Code path reads, so the same parser is used with `client` set to `codex`.
- Exit `0` with no output is success and Codex continues; exit `2` blocks on `PreToolUse`. The adapter always exits 0
  and prints nothing.
- Matcher is a regex (`""`, `"*"` or omitted matches all). Shell and `exec_command` match as `Bash`; `apply_patch`
  matches as `apply_patch`, `Edit` or `Write`; MCP tools by name. **Hosted tools such as `WebSearch` are not covered**,
  and the docs call tool hooks "a useful guardrail, not a complete enforcement boundary".
- `timeout` is in seconds, default 600. Command hooks are not supported in Work Cloud.

Verified (config page): `notify = ["python3", "/path/to/notify.py"]` passes one JSON argument but only for
`agent-turn-complete` (`type`, `thread-id`, `turn-id`, `cwd`, `input-messages`, `last-assistant-message`), so it
carries **no tool event** and is not usable here (it also carries message text). `[otel]` (`exporter = "none"` by
default, `otlp-http` or `otlp-grpc`) emits `codex.tool_decision` and `codex.tool_result` log events and a
`codex.tool.call` metric. That is an OTLP export to a collector, not a hook; the payload attributes of
`codex.tool_result` are described only as "duration, success, output snippet", so its exact fields are **unverified**
and it is not wired to this endpoint.

Copy-paste `~/.codex/hooks.json` block (merge into any existing hooks; not applied for you; use the real path):

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python C:/contextcompiler/scripts/cc_tool_event.py --client codex", "timeout": 5 } ] }
    ],
    "PostToolUse": [
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python C:/contextcompiler/scripts/cc_tool_event.py --client codex", "timeout": 5 } ] }
    ]
  }
}
```

Equivalent `config.toml` (use either this or the JSON, not both):

```toml
[[hooks.PreToolUse]]
matcher = "*"
[[hooks.PreToolUse.hooks]]
type = "command"
command = 'python C:/contextcompiler/scripts/cc_tool_event.py --client codex'
timeout = 5

[[hooks.PostToolUse]]
matcher = "*"
[[hooks.PostToolUse.hooks]]
type = "command"
command = 'python C:/contextcompiler/scripts/cc_tool_event.py --client codex'
timeout = 5
```

A new or changed hook may need to be reviewed and trusted in Codex's `/hooks` screen before it runs (third-party
reports; the official pages read here do not spell that out), so confirm in the Codex UI.

### Cursor

Source (read 2026-11-17): https://cursor.com/docs/hooks. The page states no Cursor version; the installed
Cursor 2.4.37 bundle also mentions these file names and events (corroboration only, not read in detail).

Verified:
- Locations: project `<project>/.cursor/hooks.json` (commands run from the project root), user `~/.cursor/hooks.json`
  (commands run from `~/.cursor/`), enterprise (`C:\ProgramData\Cursor\hooks.json` on Windows), team (web dashboard).
  Every matching hook runs.
- Format: top-level `"version"` (required, positive integer, use `1`) and `"hooks"` mapping event name to an array of
  definitions with `command`, optional `type`, `timeout` (seconds), `failClosed`, `matcher` (regex).
- Events used here: `preToolUse`, `postToolUse`, `postToolUseFailure`, `beforeShellExecution`, `afterShellExecution`.
- Common stdin fields: `conversation_id`, `generation_id`, `model`, `hook_event_name`, `cursor_version`,
  `workspace_roots`, `user_email`, `transcript_path`. `session_id` exists only on `sessionStart`/`sessionEnd`, so the
  adapter uses `conversation_id` as the session id (stored only as a digest).
- `preToolUse`: `tool_name`, `tool_input`, `tool_use_id`, `cwd`. `postToolUse`: adds `tool_output`, `duration` (ms).
  `postToolUseFailure`: `tool_name`, `tool_input`, `tool_use_id`, `cwd`, `error_message`, `failure_type`
  (`timeout`, `error`, `permission_denied`), `duration`, `is_interrupt`. `beforeShellExecution`: `command`, `cwd`,
  `sandbox`. `afterShellExecution`: `command`, `output`, `duration`, `sandbox`; **neither shell event has a
  `tool_use_id`**. Matcher targets for the tool events: `Shell`, `Read`, `Write`, `Grep`, `Delete`, `Task`,
  `MCP:<tool_name>`.
- Exit codes: `0` uses the JSON output; for permission hooks (`preToolUse`, `beforeShellExecution`, ...) **invalid
  JSON or a schema mismatch blocks the action**; `2` blocks (same as `permission: "deny"`); any other code is a
  failed hook and the action proceeds unless `failClosed: true`. For that reason cursor mode prints
  `{"permission":"allow"}` for `preToolUse` and `beforeShellExecution` (all matching hooks run and `deny` beats
  `allow`, so this cannot override another hook's denial). Leave `failClosed` at its default `false`.
- Mapping: `preToolUse` to `started`, `postToolUse` to `succeeded`, `postToolUseFailure` to `failed`, or `denied` when
  `failure_type` is `permission_denied`, or `interrupted` when `is_interrupt` is true; `duration` becomes
  `duration_ms`; `cursor_version` becomes `client_version`. Shell events map to tool `shell`.

Not verified: whether a shell command run through the agent fires both `preToolUse`/`postToolUse` (matcher `Shell`)
and the shell-execution events; the page does not say. Use **either** the tool events or the shell events, not both,
or one command may be counted twice. The tool events are recommended because they carry `tool_use_id`, which the gap
check joins on.

Copy-paste `~/.cursor/hooks.json` block (not applied for you; use the real path):

```json
{
  "version": 1,
  "hooks": {
    "preToolUse": [ { "command": "python C:/contextcompiler/scripts/cc_tool_event.py --client cursor", "timeout": 5 } ],
    "postToolUse": [ { "command": "python C:/contextcompiler/scripts/cc_tool_event.py --client cursor", "timeout": 5 } ],
    "postToolUseFailure": [ { "command": "python C:/contextcompiler/scripts/cc_tool_event.py --client cursor", "timeout": 5 } ]
  }
}
```

Shell-only alternative (no `tool_use_id`, so records land in `client_events_without_id` and cannot be joined by the
gap check): replace the three events with `beforeShellExecution` and `afterShellExecution` using the same command.

The adapter reads only names, ids, the phase, `duration` and `cursor_version` from the payload and, for a shell tool,
the command class; `command`, `tool_input`, `tool_output`, `output`, `error_message`, `cwd` and file paths are never
copied (covered by tests).

### Generic flags (any other tool, shell wrappers)

```
python scripts/cc_tool_event.py --client NAME --tool T --phase P [--duration-ms N] [--tool-use-id ID] \
    [--session-id ID] [--command-class C] [--client-version V]
```

`NAME` is `claude_code`, `codex`, `cursor` or `other`; `P` is one of the phases above. A wrapper can time a command
and report it:

```
sh -c 'start=$(date +%s%3N); "$@"; rc=$?; end=$(date +%s%3N);
  python scripts/cc_tool_event.py --client other --tool shell --phase $([ $rc = 0 ] && echo succeeded || echo failed) \
    --duration-ms $((end-start)); exit $rc' _ your-command args
```

Flags are the whole input in this mode: nothing is read from stdin, so no command text can reach the record.
