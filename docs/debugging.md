# Debug mode: hold a live request, look at it, decide

Debug mode pauses model requests at breakpoints so a person can continue, step, reject or stop them. An organization
admin switches it on and off from the console (**Monitoring > Debug setup**, `/debug/setup`), live, with no restart
(see "Switch it on from the console"); or it is started with `CC_PROXY_DEBUG=1`, which then decides and locks the
console switch. The setup page is always visible and readable by every signed-in user.

> **Use it on a development workspace. Never leave it on in production.** A held request keeps the agent waiting, and
> while debug mode is on any matching request of the install can be held.

Every command and default below was checked against the file named beside it.

## What it does to live requests

- The proxy checks each model request against the breakpoints. A match is **held** before it leaves for the provider;
  the client connection stays open until a person acts or the timer ends (`proxy/cc_proxy.py`, `_start_debug`,
  `DEBUG.admit` / `DEBUG.wait`).
- Every decision is made by the Rust core (`crates/cc-debug`), not by Python, and every hold, decision, refusal and
  limit is written to the audit log as a `debug.*` row (`python/context_compiler/debug_mode.py`, `flush_audit`).
- With debug mode off nothing is built and no hold step is added (`proxy/cc_proxy.py`: "off builds nothing").
- In shared mode debug mode starts only with the database (identity and audit trail); without it the proxy logs
  `debug mode not started` and holds nothing.

## Who may use it

| Privilege | Needs | Lets you |
|---|---|---|
| `run.debug.list` | `read` | See which requests are held and which breakpoints exist (no message text) |
| `run.debug.list_content` | `content` | Also see a held request's text, when content capture is on |
| `run.debug.control` | admin (`manage`) | Continue, step, reject or stop; add, change or remove breakpoints |

Source: `docs/security.md` ("Permissions"); the model is in `docs/superpowers/specs/2026-10-31-debug-mode-design.md`.
A breakpoint that covers every run or one agent needs `manage` on the organization. The setup page needs no privilege
beyond being signed in to read; its switch is separate: only an organization admin (the `config` permission with an
org-wide session) can change it (`PUT /api/debug/setup/switch`).

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CC_PROXY_DEBUG` | unset | `1` (also `true`, `yes`, `on`) switches debug mode on, read at proxy start. When it is set, to any value, it decides and the console switch is locked |
| `CC_PROXY_DEBUG_TIMEOUT_S` | `120` | Seconds a request is held before the timeout rule applies |
| `CC_PROXY_DEBUG_ON_TIMEOUT` | `reject` | `reject` refuses the held request; `release` forwards it |
| `CC_PROXY_DEBUG_MAX_PAUSED` | `8` | Most requests held at once; more are refused (`debug.limit`) |
| `CC_PROXY_DEBUG_CHECKPOINT_DIR` | `~/.context-compiler/debug-checkpoints` | Where stop checkpoints are written |

Source: `python/context_compiler/debug_mode.py` (`settings_from_env`, `default_checkpoint_dir`). A bad number falls
back to the default.

The dashboard decides whether debug is on from **the proxy's reported state** (`/__cc_status`, `debug.enabled`, read
server side with a short timeout and reused for 3 seconds), so it does not need `CC_PROXY_DEBUG` itself. The Debug page
and menu entry, the banner (which reads the same Data sources answer as the header chip), the held badge and the setup
page all use that one answer. Only when the proxy does not answer does the dashboard fall back to its own
`CC_PROXY_DEBUG` setting for forwarding `/v1/debug/*` (`python/context_compiler/dashboard/server.py`, `_debug_state`);
the setup page then says the state is unknown and which setting stands in.

## Switch it on from the console

On **Debug setup**, an organization admin sees the *Debug mode switch* card:

- **Turn it on** needs the typed word `DEBUG`, a choice of **automatic off** (15 minutes, 1 hour (default) or 4 hours),
  and the hold settings: timer in seconds (5 to 3600), what happens at the timer (`reject` or `release`, a dropdown) and
  the most requests held at once (1 to 64). Turning it **off** needs no typed word.
- Every switch writes an audit row (`debug_switch`: who, when, on or off, the settings and the expiry) before it is
  applied; if the row cannot be written the switch is not applied. The proxy also writes its own `debug.config` row when
  it starts or stops holding.
- The proxy reads the stored switch every few seconds and starts, reconfigures or disables debug mode without a restart.
  Between reads it enforces the expiry itself, so the automatic off does not depend on the database being reachable.
- Turning it off stops new requests being held. A request already held still ends by its own timer or by a decision on
  the Debug page; nothing is dropped.
- Nothing is ever held without an audit trail: shared mode needs the database; if no audit writer can be built, debug
  mode is not started and the page shows *Asked for, not running*. The switch is stored in the database
  (`cc_instance_settings`, name `CC_PROXY_DEBUG_SWITCH`), so a dashboard with no writable database shows it as unavailable.
- If `CC_PROXY_DEBUG` is set in the environment (to any value) it decides: the switch is shown locked with that reason,
  and `/__cc_status.debug.source` is `env`. Otherwise `source` is `console`, with `until` (when it turns itself off) and
  `switchable`.
- The generic **Settings > Configuration** editor never changes this setting (it answers 409 `managed_elsewhere`); it is
  labelled "Debug mode (holds live requests)".

All rules (typed word, expiry, limits, whether the environment wins) are decided by the Rust core
(`crates/cc-safety/src/debug_switch.rs`); `python/context_compiler/debug_switch.py` only stores the record and applies
the answer, and `proxy/cc_proxy.py` (`_debug_sync`) calls it on the request path.

## Or start the proxy with debug mode on

From the repository folder. While `CC_PROXY_DEBUG` is set it decides and the console switch is locked.

**Windows PowerShell**

```powershell
$env:CC_PROXY_DEBUG = "1"
$env:CC_PROXY_DEBUG_TIMEOUT_S = "120"
$env:CC_PROXY_DEBUG_ON_TIMEOUT = "reject"
$env:CC_PROXY_DEBUG_MAX_PAUSED = "8"
python proxy/cc_proxy.py
```

**bash**

```bash
export CC_PROXY_DEBUG=1
export CC_PROXY_DEBUG_TIMEOUT_S=120
export CC_PROXY_DEBUG_ON_TIMEOUT=reject
export CC_PROXY_DEBUG_MAX_PAUSED=8
python proxy/cc_proxy.py
```

Optionally add `CC_PROXY_DEBUG_CHECKPOINT_DIR` to put checkpoints elsewhere.

### Restart a running proxy gracefully

`/__cc_shutdown` answers on loopback only and stops the proxy cleanly (`proxy/cc_proxy.py`, `_handle_shutdown`). With
the compile checkpoint healthy it flushes first and answers 200. Otherwise it answers 409 with the re-cache cost;
`?force=1` restarts anyway and accepts one re-cache of each warm conversation (`docs/cache-recovery.md`, "The restart
guard"; `docs/support-runbook.md`).

```powershell
Invoke-RestMethod "http://127.0.0.1:8760/__cc_shutdown?force=1"
```

```bash
curl "http://127.0.0.1:8760/__cc_shutdown?force=1"
```

(Port 8760 is the default, `CC_PROXY_PORT`.)

### Check that it is on

`/__cc_status` carries a `debug` block (`proxy/cc_proxy.py`, `_debug_status`): `enabled`, `requested` (asked for but
could not start), `available` (the core has debug mode), `held`, `timeout_s`, `on_timeout`, `max_paused`,
`checkpoint_dir_writable`. No path and no request is in it.

```powershell
(Invoke-RestMethod "http://127.0.0.1:8760/__cc_status").debug | ConvertTo-Json
```

```bash
curl -s http://127.0.0.1:8760/__cc_status | python -c "import sys,json; print(json.load(sys.stdin)['debug'])"
```

In the console: the state on **Debug setup** reads *On*, a red **Debug mode is ON** banner shows on every page, and
**Debug** appears under Tools in the menu.

## Add the first breakpoint

Open **Debug** (`/debug`) and use **Add** under Breakpoints. *Scope* says which runs it covers (every run, one agent,
one session); *trigger* says when it fires (every request, every tool call, or a condition such as a cost above a
number). Start with every run and every request on a development workspace.

## Send a test request and see it held

Send a request through the proxy; it waits because the proxy holds it. It is a real model request, so it costs a few
tokens once released. Replace `YOUR_MODEL`.

```powershell
$body = '{"model":"YOUR_MODEL","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}'
Invoke-RestMethod "http://127.0.0.1:8760/v1/messages" -Method Post -ContentType "application/json" -Headers @{ "x-api-key" = $env:ANTHROPIC_API_KEY; "anthropic-version" = "2023-06-01" } -Body $body
```

```bash
curl http://127.0.0.1:8760/v1/messages \
  -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01" -H "content-type: application/json" \
  -d '{"model":"YOUR_MODEL","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}'
```

It appears on the Debug page under *Held requests* with its time left. Then:

| Action | Effect |
|---|---|
| Continue | Releases it to the provider as it is |
| Step | Releases it and arms the session: the session's next request is held too |
| Reject | Refuses it; the agent gets an error, nothing is sent to the provider |
| Stop with checkpoint | Refuses it, keeps the session stopped (later requests are refused) and writes a sealed checkpoint |

The checkpoint is a sealed handoff package of **facts only** (session, run, agent, model, turn, bytes, guard verdict,
breakpoint, seconds held, who stopped it, session estimates), never message text. It is stored as
`<checkpoint dir>/<package_id>.json`; the `debug.checkpoint` audit row carries the id, and a failed checkpoint never
undoes the stop (`docs/superpowers/specs/2026-10-31-debug-mode-design.md`, "Follow-up rulings: F3"). The same HTTP
calls exist for scripts: `GET /v1/debug/paused`, `POST /v1/debug/paused/{id}/continue|step|reject|stop`,
`GET|POST /v1/debug/breakpoints` (`proxy/cc_proxy.py`, `_handle_debug`).

## How held requests end

- **Timeout:** at `CC_PROXY_DEBUG_TIMEOUT_S` the request is rejected, or released if `CC_PROXY_DEBUG_ON_TIMEOUT=release`.
- **Limit:** with `CC_PROXY_DEBUG_MAX_PAUSED` held, the next request is refused, not queued.
- **Switching off from the console (or its timer):** nothing new is held; what is already held ends by its timer or a decision.
- **Restarting** the proxy ends the process, so held connections are closed. Continue or reject what you can first.

## Switch it off

From the console: press **Turn off** on the switch (or let its timer run out). When `CC_PROXY_DEBUG` is set instead: continue or reject what is held, restart as above, and start the proxy in a shell where the variable is not set
(PowerShell `Remove-Item Env:CC_PROXY_DEBUG`, bash `unset CC_PROXY_DEBUG`). The setup page returns to *Off* and the
banner and the Debug menu entry go away.

## Debug or Debugger?

| | Debug | Debugger |
|---|---|---|
| Does | Holds a live model request until a person acts | Watches requests for a condition and raises a breakpoint packet |
| Page | Debug (`/debug`) | Debugger (`/debugger`, `/api/breakpoints/*`) |
| Needs a restart | No when switched from the console (organization admin); yes with `CC_PROXY_DEBUG=1` | No |
| Effect on traffic | The agent waits; can be rejected or stopped | Observes by condition (production and development modes) |

They are separate modules: `python/context_compiler/debug_mode.py` (Debug) and `python/context_compiler/breakpoints.py`
(Debugger).

## Follow-up: when it was last switched

The setup page shows who switched debug mode last and when, from the console switch record. A start with
`CC_PROXY_DEBUG=1` is not a console switch, so nothing is shown for it (`dbg-switch-history` in the data-capture register).

