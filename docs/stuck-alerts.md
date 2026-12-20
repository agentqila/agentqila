# Stuck agents and tools

The dashboard raises a rule-based alert when an agent, a tool call or a model call has shown no progress for longer
than its limit. The alerts appear in Overview > Needs attention and in Safety > Alerts ("Stuck agents and tool calls").
They can also be sent to a webhook or Slack channel.

Each alert says "no activity for N min", and never "dead". The proxy sees requests, not process exits. It cannot tell
a finished run from a crashed one, or from one that is waiting for a person.

## Detectors

All three detectors read existing tables (`cc_runs`, `cc_spans`, `cc_llm_usage`). A run's *family* is the root run
plus its descendants down to 4 levels (child, grandchild, ...), so a grandchild's activity counts for its root. A
descendant attributed to another workspace than its root is left out with its subtree; a run with no attribution row
counts as `ws_default` on both sides. The check uses the database clock (`now()`), not the dashboard host's.

| Detector | Raised when | Default limit |
|---|---|---|
| Agent quiet (`agent`) | The family still has an open span. Its last event was a model reply (a usage row). No usage row and no span activity followed for the limit, and no tool call is open. | 15 min |
| Tool call open (`tool`) | A tool span has been open for longer than its limit. The alert names the tool (validated name only), the run, the sub-agent and its agent type. | 10 min |
| No model reply (`model`) | The family's last event was span activity (a tool result or a turn start), so the client's next model request was due. No usage row arrived for the limit. The proxy writes the usage row after the reply, so this detector cannot tell a request that is still waiting from a client that never sent one. | 10 min (the proxy waits up to 600 s for response headers) |

A tool call open inside its limit is legitimate work, so no agent alert is raised while it runs. Past its limit, the
tool detector reports it, and still no agent alert is raised. This keeps one episode per cause.

**Severity:** `warn` at the limit (a low-impact Needs attention item). `critical` at 3x the limit, capped at 25 min.

## Lifecycle

- **Raised once** per episode. The dedup key is `stuck:<detector>:<run or span id>:<quiet start>`, and it is unique in
  the table, so the same episode is never raised twice.
- **Still stuck:** each check updates the alert's age, its severity and the time it was last seen.
- **Auto-resolve:** `activity` means new activity arrived. `ended` means the run's spans closed (or the tool span
  closed) with real end times. `reaped while quiet` means the dashboard's reaper closed the span. The reaper back-dates
  the end time to before the check last saw the span open, which is how this case is recognised. `disabled` means
  detection was switched off for the workspace. `gone` means the run is no longer recorded. Every resolved alert
  records `resolved_at` and how long the quiet lasted. For `reaped` that is a lower bound: until the check last saw
  the span open.
- **Cooldown:** after an episode resolves, the same detector and subject are not raised again for `cooldown_min`
  (default 30 min).

## Limits

- **No threshold above 25 minutes.** The reaper closes a span that has been idle for 30 minutes, and the alert then
  resolves as reaped.
- **The dashboard process must run.** The check runs in the dashboard, every `CC_STUCK_INTERVAL_S` seconds (default 60,
  jittered by +/-20%). If only the proxy runs, without a dashboard, no stuck alert fires.
- **A crash cannot be told from waiting.** An interactive session where a person is reading the answer looks the same
  as a stopped client. Use `CC_STUCK_IGNORE_CLIENTS`, or a longer `agent_min` for that client, if this is noisy.
- **Reaper dependency.** Spans opened more than 24 h ago are not candidates. With the reaper not running (no dashboard),
  an episode whose spans never close ends as `gone` once its run leaves the 24 h window.
- **Run indexes.** The check relies on the run indexes (`runs.RUN_INDEX_STATEMENTS`, built CONCURRENTLY, including
  `idx_spans_open_run` on open spans). Without them the check may time out; it then shows as failing (below).
- **Bounded cost.** Each check reads at most 500 root runs, 5,000 family runs and 2,000 open tool spans. It runs as
  one transaction with a 5 s statement timeout and an overall 8 s budget; a tick over budget is rolled back (nothing
  partial is written) and recorded as failing. GET /api/alerts/stuck carries `check` (`last_tick_at`, `last_ok_at`,
  `last_error`, `fail_count`) and `available`; the Alerts section shows a warning line when the check fails or the
  core is missing. A try-advisory lock makes sure only one replica runs a check.

## Settings

Install defaults come from the environment. A workspace override (Safety > Alerts > Settings, admin only) is stored in
`cc_stuck_settings` and may only **tighten** the install values.

| Variable | Default | Meaning |
|---|---|---|
| `CC_STUCK` | `on` | Detection on or off. With `off`, the periodic check does not start. |
| `CC_STUCK_INTERVAL_S` | `60` | Check interval in seconds (minimum 15). |
| `CC_STUCK_AGENT_MIN` / `CC_STUCK_TOOL_MIN` / `CC_STUCK_MODEL_MIN` | `15` / `10` / `10` | Limits in minutes, clamped to 1-25. |
| `CC_STUCK_TOOLS` | none | Per-tool limits, `name=min,...`, e.g. `cargo=20,npm=15` for long build tools. |
| `CC_STUCK_CLIENTS` / `CC_STUCK_AGENT_TYPES` | none | Per-client and per-agent-type agent limits (`name=min,...`). The tightest one applies. |
| `CC_STUCK_IGNORE_TOOLS` / `_CLIENTS` / `_AGENT_TYPES` | none | Comma lists that are never alerted on. |
| `CC_STUCK_ALLOW_WS_DISABLE` | `0` | `1` lets a workspace override switch detection off or add ignore entries. Off: such a change is refused (422 `install_forbids`). |
| `CC_STUCK_COOLDOWN_MIN` | `30` | Minutes after a resolve before the same subject can be raised again. |
| `CC_STUCK_WEBHOOK_URL`, `CC_STUCK_WEBHOOK_KIND` | none, `webhook` | The only notification channel (`webhook` or `slack`); no other channel is used as a fallback. Sent synchronously after the tick commits, 3 s timeout, never following a redirect, to an address validated at connect time. The real outcome is recorded: `sent`, `failed`, `timeout` or `refused_by_outbound_policy`. Only `sent` counts toward the hourly cap; a failed or timed-out send is retried once per episode, after the cooldown. |
| `CC_STUCK_NOTIFY` | `on` | Set to `off` to keep a configured channel silent for stuck alerts. |
| `CC_STUCK_NOTIFY_PER_HOUR` | `5` | Notifications per workspace and hour (counted in the database, so the cap holds across replicas). |

A workspace override is subject to these rules:

- A threshold must be between 1 and the install value.
- A per-tool, per-client or per-agent-type entry must be between 1 and the install's value for that name, or the base
  limit if the install has no entry for it.
- `notify` can switch notifications off. It can switch them on only when the install has a channel.
- `cooldown_min` can only be raised, and `notify_per_hour` can only be lowered.
- The `enabled` switch and the ignore lists are allowed only with `CC_STUCK_ALLOW_WS_DISABLE=1`, so a workspace cannot
  hide alerts from the org owner by default. The org-wide list states, per workspace, how many ignore entries its
  override has (counts only). `CC_STUCK=off` still turns detection off for the install.
- Names are validated (`[A-Za-z0-9_.:-]`, at most 64 characters, at most 50 entries).

A refused change answers 422 with every refused field. Every accepted change is written to the audit log
(`stuck_settings_change`) before it is applied. If the audit row cannot be written, the change is not applied.

## API

- `GET /api/alerts/stuck?state=open|resolved&days=1..30&clients=` needs the read permission and is
  workspace-scoped. Shared mode returns only the caller's workspace. Local mode, or an org-wide view, returns every
  workspace with a `workspace_id` label. The answer is cached for 15 s and bounded by the read timeout.
- `GET /api/alerts/stuck/settings` needs the read permission. It returns the install values, the override, the
  effective values and the limits.
- `PUT /api/alerts/stuck/settings` needs the config permission and is audited. It takes a JSON settings object, and
  `{}` clears the override.

## Rulings

- **One combined state machine in Rust.** The thresholds, the settings rules, the dedup key, the cooldown,
  auto-resolve, the reaped rule and the notification rate limit are all in `cc_analytics::stuck`. Python only reads
  rows and writes results. Cost if wrong: a change in behaviour needs a core build.
- **New tables `cc_stuck_alerts` and `cc_stuck_settings` (workspace-direct RLS), not `cc_quality_alerts`.** This
  branch's `cc_quality_alerts` is agent-score shaped, with no source or workspace column. An episode needs its own
  lifecycle columns. Cost if wrong: a later unified alert table must migrate these rows.
- **The model detector is inferred.** No table records an in-flight model request: trace steps and usage rows are
  written after the reply. "Last event was span activity and no usage row followed" is used instead, and worded as
  "no model reply". Cost if wrong: a client that stops right after a tool result is reported as a model wait, not as
  an agent stop.
- **Notifications are off unless `CC_STUCK_WEBHOOK_URL` is set** (review: no fallback to the anomaly channel). The Guard rule channels (`cc_rule_channels`) are not used, because their delivery is tied to rule
  firings. Cost if wrong: an install with only Guard channels gets no stuck notifications until it sets the variable.
- **A workspace may disable detection or add ignores only when the install permits it** (review ruling). Cost if
  wrong: a workspace with a legitimately noisy client must ask the install owner.
- **Critical is capped at 25 min.** 3x the 10-minute default would be 30 min, which the reaper never lets an episode
  reach. Cost if wrong: critical comes sooner than 3x for limits above 8 min.
- **No new tab.** The section is on the Safety hub Alerts tab, and the items appear in Overview Needs attention.
  Capability and hub parity are unchanged.
