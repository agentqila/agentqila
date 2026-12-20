# Support runbook

Pilot readiness item 9's last gap: a written walkthrough for the person supporting a pilot install, not just the
underlying fields (already `done` and tested — see the "what exists" row in
pilot-readiness.md). This page is "what do I do", in order; it links to
[security.md](security.md) and [trust-boundaries.md](trust-boundaries.md) for the why.

## First move, always: `/__cc_status`

Both the proxy and the dashboard answer a status endpoint, loopback-only, no auth required (it is read-only and
tells you nothing a loopback caller couldn't already see):

```bash
curl -s http://127.0.0.1:8760/__cc_status | python3 -m json.tool   # the proxy (default port 8760)
```

Read it field by field, not as a blob:

| Field | What it tells you | If it looks wrong |
|---|---|---|
| `version` | `{version, python_version, core, commit, match}` — the Python package's version against the loaded native Rust core | `match: false` means a stale or mismatched build. See "Version mismatch" below. |
| `guard_enabled` | Whether the runaway guard, cache checks and rule actions are on at all | Off when `CC_PROXY_GUARD=0`; if you expected guard behavior and it's off, check that env var first before anything else |
| `safe_to_restart`, `active_sessions`, `active` | Whether any session has unflushed state the proxy would lose on restart | Don't restart the proxy while `safe_to_restart: false` without expecting to lose that session's in-flight guard state |
| `loader` | Settings-loader health: failed config loads, the latest failure's type, last successful load | A non-null `error` here means the proxy is running on its last-known-good settings, not what's currently in `cc.config.json` — fix the file and watch this clear |
| `rules.count`, `rules.error` | How many guard rules are active, and why the stored or configured set wasn't (fully) used | A non-null `rules.error` with a lower-than-expected `count` means a rule failed validation and was dropped; the proxy keeps running on its defaults for that rule only |
| `rules.actions` | The rule-action runner's queue: dropped jobs, failed writes | Non-zero drops under load means the action queue filled; this is independent of whether rules themselves fired |
| `tool_decisions.enabled` / `.recording` / `.exported` | Whether tool-call outcomes are tracked, stored (needs Postgres), and exported (needs OpenTelemetry) | `enabled: true` but `recording: false` almost always means no `metrics_dsn` is configured — check `cc.config.json`, not the proxy logs |
| `otel` | OpenTelemetry export: availability, level, exported/dropped/failed counts | `available: false` with a `reason` tells you why in one line; never guess from missing traces downstream |
| `core_build` | Whether the loaded native extension was built from the sources currently on disk | A mismatch here, distinct from `version.match`, means a dev rebuild is needed (`cd python && python dev_build_core.py`) even though the version strings agree |
| `attachments` | Attachment handling status (`enabled`, and its own counters when on) | — |
| `content_recording` | What content storage is actually doing right now (its sibling `content_protection` on other surfaces is only a hint — this field is the live truth) | If a user expects stored content and this says otherwise, `CC_PROXY_STORE_CONTENT` is the switch, not a bug |
| `moderation` | Content moderation status and counts | — |
| `attribution` | Mode (`local`/`shared`), counts by token-decision outcome, cache hits, listener health, auth epoch — tested: [`test_proxy_workspace_tokens.py::test_status_reports_attribution`](../python/tests/test_proxy_workspace_tokens.py) | `listener_ok: false` means the Postgres `cc_auth` LISTEN connection dropped — token revocations will lag until it reconnects; see "Auth listener down" below |
| `tool_access` | Tool-gate status and counts — tested: [`test_proxy_tool_filter.py::test_status_reports_tool_access`](../python/tests/test_proxy_tool_filter.py) | — |
| `budgets` | Budget enforcement status and counts — tested: [`test_proxy_budgets.py::test_status_reports_budgets`](../python/tests/test_proxy_budgets.py) | — |
| `compile_cache` | The Rust compiler result cache: hits, misses, evictions, entries, bytes, limits | A low hit rate alone is not a problem; it only matters if savings/latency look off too |

The dashboard's own status (under its admin routes) mirrors the parts of this that are dashboard-specific
(`dashboard/server.py`); the settings and defaults behind every field above are the single
[security.md, "Settings reference"](security.md#settings-reference) table — check there before assuming a default.

## Logs

There is no persistent log file by default: both the proxy and the dashboard log to stdout/stderr at `INFO`
(`proxy/cc_proxy.py`: `logging.basicConfig(level=logging.INFO, format="[AQ Proxy] %(message)s")`). Whatever
supervises the process (systemd, Docker, a terminal) is where the logs actually land — check there, not for a file
on disk.

The **one** opt-in log file is the proxy's debug log (`CC_PROXY_DEBUG_LOG=1`, or a path): every line is redacted
the same way stored content is, rotated at `CC_PROXY_DEBUG_LOG_MAX_MB` (default 50) with 3 backups
([security.md, "What is stored"](security.md#what-is-stored)). If an old build's unredacted
`demo/cc_proxy_debug.log` is still on disk, see [security.md, "Delete the old debug log"](security.md#delete-the-old-debug-log)
before anything else — treat any credential that ever appeared in it as exposed.

## Version mismatch

`/__cc_status`'s `version` field, or `cc-dashboard --version`, carries `{version, core, commit, match}`.
`match: false` means the installed Python package and the compiled native extension disagree — almost always an
old wheel, or a dev tree where the Rust side was rebuilt and the Python side wasn't (or vice versa). The process
keeps running on the mismatched core (the proxy must not go down for a version string — `versioning.py` module
docstring), so this is a thing to fix, not an outage to firefight:

- Installed from a wheel: reinstall (`pip install --force-reinstall context_compiler[dashboard]`).
- Working from source: `cd python && python dev_build_core.py`, then re-check `/__cc_status`.
- `core_build` (a separate field) catches the same class of problem one layer earlier — "the loaded core was built
  from sources that don't match what's on disk now" — even when `version.match` still says `true`; check both.

## Restarting the proxy (compile checkpoint)

With the checkpoint on and healthy, restarting the proxy no longer re-caches warm conversations: `/__cc_shutdown`
flushes first and, when the flush succeeds within 2 s, answers `200` with `"checkpoint": "recoverable"` instead of the
409 re-cache warning. Look at `/__cc_status` > `checkpoint` ([cache-recovery.md](cache-recovery.md#reading-__cc_statuscheckpoint)):

- `restart.state: recoverable` (flushed at most 2 s ago): safe. `stale`: healthy but not flushed lately; the shutdown
  flushes again. `unhealthy`: see `off_reason` and `last_flush_error`.
- **The restart guard still refuses (409)** when the checkpoint is off (`off_reason`: `disabled`, `no_key`, `bad_key`,
  `no_dsn`, `permissions`, `locked`, `error`), when it has an open or flush error, or when the final flush does not
  finish within 2 s. Fix the reason, or restart with `?force=1` and accept one re-cache of each warm conversation.
- **`no_key` in shared mode:** set `CC_CHECKPOINT_KEY` (or `CC_CHECKPOINT_KEY_FILE`) to the same value on every
  replica. `locked`: another process holds the local store; a second proxy on the same machine runs without it.
- **After an upgrade** that changes the compiler, each conversation re-caches once (the stored decisions belong to the
  old compiler and are ignored); this is expected. The same happens once after the conversation-key change in the
  release that introduced the checkpoint.
- **Rotating `CC_CHECKPOINT_KEY`** makes every stored digest unverifiable: one re-cache per conversation, then it
  recovers. `agentqila checkpoint clear` does the same on purpose (`status` shows sizes and counts without the
  key; its numbers are unverified).
- `pins_mismatched` or `records_corrupt` rising means entries were refused (changed compiler, tampering, damage);
  affected items compiled cold. A crash loses at most about the last second of new items.

## Auth listener down (`attribution.listener_ok: false`)

Shared mode's token revocation relies on a Postgres `LISTEN`/`NOTIFY` connection (`cc_auth`); if it drops, a
revoked token can keep working until the listener reconnects, and a new grant can lag. This is the same mechanic
documented for tool access's 60-second facts cache
([security.md, "Tool filtering"](security.md#tool-filtering-shared-mode)): loosening a grant always lags briefly by
design, but `listener_ok: false` means *revocations* might be lagging too, which they normally aren't. Restarting
the proxy process re-establishes the listener; there is no separate reconnect command.

## Usage rows kept in the outbox (`recording` in `/__cc_status`)

While the database is away, usage rows go to the proxy's outbox and are replayed when it is back:
`recording.outbox_backlog` and `recording.backlog_age_s` should fall to 0 within seconds of recovery.

- **`mandatory_quarantined` > 0:** the database refused a row 5 times for its data, so it was set aside. Look in the
  proxy log for `quarantined`.
- **`outbox_locked_by_other: true`:** two processes share one `CC_OUTBOX_DIR`. Give each replica its own directory.
- **`full: true`:** the 1 GiB cap was reached and new rows are being dropped (counted in `outbox_dropped_full`).
- **Replays not deduplicated** (`recording.idem_index` is not `valid`): create the index by hand as the table's
  owner, outside any transaction:
  ```sql
  SET lock_timeout = '5s';
  CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ux_cc_llm_usage_idem_key ON cc_llm_usage (idem_key)
    WHERE idem_key IS NOT NULL;
  ```
  If a failed build left the index `invalid`, run `DROP INDEX CONCURRENTLY IF EXISTS ux_cc_llm_usage_idem_key;` first.
  Never do this while `recording.idem_index` is `building_elsewhere`: another replica is building it.
- **`recording.schema` is `lock_timeout`:** a long query held `cc_llm_usage` and the proxy started on the columns it
  already had. Restart the proxy once the query is done, or add the columns by hand (see
  `docs/handoff/proxy-hardening/RELEASE.md`).

## Password reset

`cc-dashboard --reset-admin-password`, run on the machine the dashboard is on, prints a new password. Tokens
issued before the reset stay valid until they expire (`CC_TOKEN_EXPIRY_HOURS`, default 24) — a reset does not force
other sessions out immediately ([security.md, "On your own machine"](security.md#on-your-own-machine-the-default)).
If you need those sessions out *now* too, that is a separate action (revoke or expire the specific tokens), not
part of a password reset.

## Refusal codes, by surface

Each surface documents its own refusal codes in depth; this is the index so you know which section to open instead
of guessing:

| Surface | Where the codes are |
|---|---|
| Workspace tokens (shared mode) | [security.md, "Workspaces and workspace tokens"](security.md#workspaces-and-workspace-tokens-shared-mode) — every refusal code, what triggers it, and whether it's recoverable |
| Tool filtering | [security.md, "Tool filtering"](security.md#tool-filtering-shared-mode) — what is withheld vs. refused vs. fails closed |
| Workspace budgets | [security.md, "Workspace budgets"](security.md#workspace-budgets-shared-mode) — outcomes, codes, fail modes, sticky exhaustion, overshoot |
| Governed handoffs | [governed-handoff.md](governed-handoff.md) — the built-in block codes (`malformed_package`, `expired`, `replayed`, …) |
| Dashboard route access | [trust-boundaries.md](trust-boundaries.md#5-browser--operator--dashboard) — permission model and WebSocket close codes (4401/4403) |

## What this runbook is not

It is not a replacement for reading the error itself. Every status field and refusal code above names the file
that defines it; when in doubt, that file (not this page, and not guessed behavior) is the source of truth — the
same discipline [data-map.md](data-map.md) and [trust-boundaries.md](trust-boundaries.md) hold themselves to.
