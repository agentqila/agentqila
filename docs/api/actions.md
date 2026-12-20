# Actions API

The Action Center routes of the dashboard server (port 8741). The dashboard does not serve an OpenAPI page, so this file is
the reference for these routes; a test (`python/tests/test_actions_api_docs.py`) fails when a route of
`dashboard/actions_api.py` is not listed here.

Any client can call them, not only the dashboard: send the dashboard API key or a signed token as
`Authorization: Bearer <token>`. Every route declares one permission (`read` or `write`); a caller without it gets 403. In a
shared install the answers are limited to the caller's workspace and level (`X-CC-Level` picks a level the caller may see).
All numbers and words are decided by the Rust core (`cc_analytics::actions`, `cc_analytics::action_meta`); the routes only
read, store and return them.

Errors are `{"error": "<code>"}` with the status shown. Common ones: `400 bad_key | bad_body`, `403 level_not_allowed`,
`404 action_not_found`, `409 stale | invalid_transition`, `413 body_too_large`, `429 rate_limited`,
`503 actions_unavailable | audit_unavailable` (`{"available": false}` when the Rust core of the install is too old).

An action key is `kind:discriminator` (letters, digits and `._:@~-`, 3 to 256 characters), for example
`advisor:cache_write_heavy:cache`.

## The action record

Every action of `GET /api/actions` and `GET /api/runs/{run_id}/actions` carries, besides its evidence, impact and fix:

| Field | Meaning |
|---|---|
| `rank` | Position by impact among the viewer's open actions (1 is first). `null` once the action is no longer open. |
| `verify.target` | The goal of the verify metric, stored with the action: `{text, from, to, cmp, unit}`. `text` is for people ("from 57% to under 5%"); `from` is the figure when the action was first seen and never moves; `cmp` is `under`, `at_most`, `over` or `direction`. |
| `preview_range` | The expected effect of the last saved preview that gave a number: `{low_usd_week, high_usd_week, window_days, scope, at_ms}`. `null` when none. |
| `range_verdict` | The measured effect against that range: `{verdict, side, measured_usd_week, text, promote}`. `verdict` is `within_range`, `outside_range` (`side` is `below` or `above`) or `not_measured`. `promote` is true only inside the range ("within range, promote?"). `null` when there is no range. |
| `pilot` | The pilot status, see below. Always present. |
| `detected_assets` | Real asset names the action was detected in (a tool, an MCP server, an agent), as the producer knows them. Empty when the producer names none; never invented. |

The pilot object: `{status, scope, days, started_at_ms, ends_at_ms, days_left, promoted_at_ms, applied_at_ms,
applied_scope, version, allowed}`. `status` is `none`, `piloting`, `pilot_complete` (the days are over), `promoted` or
`applied`. `allowed` lists the steps still open: `pilot`, `promote`, `apply`. `version` is the value to send back as
`expected_version`.

## GET /api/actions

Permission `read`. The ranked list for the viewer's level, with the roll-up of what is owned below. Query: `level`
(`user|workspace|department|org`; a local install ignores it), `scope` (keep the actions detected at that place, such as
`run:<id>` or `workspace`).

```
GET /api/actions
```
```json
{
  "available": true, "level": "local", "levels": [], "scope": null, "partial": [], "state_available": true,
  "actions": [{
    "id": "advisor:slow_tools:errors:Bash", "kind": "tool_failure", "title": "Bash calls often fail",
    "rank": 1, "phase": "open",
    "verify": {"metric": "failed calls", "expected": "down", "unit": "percent",
               "target": {"text": "from 57% to under 5%", "from": 57.0, "to": 5.0, "cmp": "under", "unit": "percent"}},
    "preview_range": {"low_usd_week": 3.0, "high_usd_week": 6.0, "window_days": 7, "scope": "workspace", "at_ms": 1764374400000},
    "range_verdict": {"verdict": "within_range", "side": "", "measured_usd_week": 4.2, "promote": true,
                      "text": "Measured $4.20 a week, within the expected $3.00 to $6.00 a week."},
    "pilot": {"status": "piloting", "scope": "workspace", "days": 7, "days_left": 5, "version": 1, "allowed": ["promote", "apply"]},
    "detected_assets": ["Bash"]
  }],
  "push": [], "yours": {}, "below": {}, "total": {}, "counts": {}, "dropped": []
}
```

## GET /api/runs/{run_id}/actions

Permission `read`, run scope. The actions of one run (advisor findings, signals that are watch or bad, open stuck alerts),
ranked, with the same fields as above. `400` for a bad run id, `404` for an unknown run.

## POST /api/actions/{key}/state

Permission `write`. Body `{"action": "accept|snooze|dismiss|escalate|done|reopen", "reason"?, "until_ms"?, "owner"?,
"kind"?, "run_id"?, "expected_version"?}`. The audit row is written first. Answers `{key, status, owner, reason,
snooze_until_ms, escalated_to, version, from}`; `409 stale` when the row moved on.

```
POST /api/actions/advisor:cache_loss:cache/state
{"action": "accept", "kind": "cache_miss"}
```

## POST /api/actions/{key}/preview

Permission `read`. Body `{"window_days": 7 | 30, "scope"?: "workspace" | "agent:<id>"}`. Simulates the fix over recorded request
sizes and keeps the answer with the action (`saved: false` on a read-only install). `404 no_preview` when the action offers
no fix to preview. Nothing else changes.

## POST /api/actions/{key}/pilot

Permission `write`. Starts a pilot of the fix on a scope for some days. Body:

| Field | Meaning |
|---|---|
| `scope` | `workspace` (default) or `agent:<id>`. |
| `days` | 1 to 30, default 7. |
| `run_id` | Where to find a run-level action. |
| `expected_version` | The `pilot.version` you read; `409 stale` when it moved. |

```
POST /api/actions/advisor:cache_write_heavy:cache/pilot
{"scope": "agent:payments", "days": 7}
```
```json
{"key": "advisor:cache_write_heavy:cache", "step": "pilot", "from": "none",
 "pilot": {"status": "piloting", "scope": "agent:payments", "days": 7, "days_left": 7, "version": 1,
           "started_at_ms": 1764374400000, "ends_at_ms": 1764979200000, "allowed": ["promote", "apply"]}}
```

Refusals: `400 bad_scope | bad_days`, `409 invalid_transition` (a pilot is already running), `404 action_not_found`. A finished
pilot (`pilot_complete`) may be started again.

## POST /api/actions/{key}/promote

Permission `write`. Keeps what the pilot did. Body `{"run_id"?, "expected_version"?}`. Allowed while `piloting` or
`pilot_complete`; otherwise `409 invalid_transition`. Answers the same shape as the pilot route with `"step": "promote"`.

## POST /api/actions/{key}/apply

Permission `write`. Applies the fix to the whole parent level (the action's `escalates_to`). Body `{"scope": "parent",
"run_id"?, "expected_version"?}`. A pilot is advised, not required: apply is allowed from `none`, `piloting`, `pilot_complete`
and `promoted`. In a shared install the caller's scope must reach the parent level (`403 level_not_allowed`).

```
POST /api/actions/advisor:cache_write_heavy:cache/apply
{"scope": "parent"}
```
```json
{"key": "advisor:cache_write_heavy:cache", "step": "apply", "from": "promoted",
 "pilot": {"status": "applied", "applied_scope": "parent:workspace", "version": 3, "allowed": []}}
```

Refusals: `400 bad_scope` (anything but `parent`), `400 no_parent_level` (the action has no parent level), `409 invalid_transition`
(already applied). These routes record the decision and its audit row; they do not themselves change a proxy setting.

## GET /api/actions/{key}/example-request

Permission `read`. One recorded request as it was sent and as it would be sent with the fix. Query: `window_days` (`7` or `30`,
default 7), `scope` (`workspace` or `agent:<id>`). It picks the request the fix changes most.

Privacy: it follows the content-capture setting of the proxy. With capture off (or unknown) the answer is metadata only: sizes
and keyed ids, never text. With capture on it also carries the stub sentence that replaces an old tool result. The original
text of a result is never returned here; it stays behind the audited restore.

```
GET /api/actions/advisor:cache_write_heavy:cache/example-request?window_days=7
```
```json
{"available": true, "key": "advisor:cache_write_heavy:cache", "window_days": 7, "scope": "workspace", "truncated": false,
 "content_capture": "off",
 "example": {"request_id": "5f0c...", "ts_ms": 1764374400000, "agent_id": "payments", "tokens_removed": 9970,
   "before": {"label": "before", "input_tokens": 20000, "tool_tokens": 10020,
              "units": [{"unit_id": "9a1f...", "tokens": 10000, "stubbed": false}]},
   "after":  {"label": "after", "input_tokens": 10030, "tool_tokens": 50,
              "units": [{"unit_id": "9a1f...", "tokens": 30, "stubbed": true}]},
   "content": {"mode": "metadata_only", "stub_text": null,
               "note": "Content capture is off, so only sizes and ids are shown. Turn capture on to see the stub sentence."}}}
```

`404 no_example` when the action offers no fix to show, `404 no_example_request` when no recorded request would change,
`400 bad_query`.
