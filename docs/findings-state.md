# Findings workflow state

Team state for the "Needs attention" list (acknowledge, snooze, fix, dismiss, reopen, owner), stored on the server
per workspace. Before this, Done / Snooze / Dismiss were in each browser's localStorage. The browser copy is still
there as the fallback.

Acceptance: dismissing one approval never hides another approval, another workspace's item, or a later occurrence.

## Model

- **Identity.** `finding_key = detector:entity`, the same as the client item id (`${detector}:${entityKey}`).
  - Detector: `[A-Za-z0-9._@-]{1,64}`, the entity charset without `:`. The key splits at the first `:`. Case, `_` and
    `.` are kept, because attention-p0's `itemId` produces detectors such as `over-Budget_1` and `.hash8` forms.
  - Entity: `[A-Za-z0-9._:@-]+`. It has no `/` because the key is one URL path segment. attention-p0 hashes level ids
    that contain `/` into a safe form.
  - The contract is pinned by `fixtures/attention_item_ids.json`, a set of real attention-p0 `itemId` outputs. Both
    validators (Rust `FindingKey::parse` and the client's `validKey`) are tested against it.
  - The whole key is at most 256 bytes.
- **Evidence.** An opaque string of at most 256 bytes with no control characters, such as a hash or counts. It is
  never content. The server only compares it for equality.
- **Status.** `open` (the default), `acknowledged`, `snoozed`, `fixed`, `dismissed`.
- **Owner.** A principal id of up to 128 characters (`A-Za-z0-9._@:-`), or empty.
- **Reason.** Up to 500 bytes. Required for fix and dismiss.

The Rust core decides every rule: `cc_analytics::findings` (`transition`, `effective`, `merge_view`). Python reaches
it through `_core.findings_op(json)`.

## Transitions

| from \ action | ack | snooze(until) | fix(reason) | dismiss(reason) | reopen | assign(owner) |
|---|---|---|---|---|---|---|
| open | acknowledged | snoozed | fixed | dismissed | refused | owner only |
| acknowledged | refused | snoozed | fixed | dismissed | open | owner only |
| snoozed | acknowledged | snoozed (new end) | fixed | dismissed | open | owner only |
| fixed / dismissed | refused | refused | refused | refused | open | owner only |

"Refused" answers 409 `invalid_transition`. The other refusal codes are `reason_required`, `bad_until` (not in the
future, or more than 30 days ahead), `oversized`, `bad_owner`, `bad_evidence`, `bad_key` and
`authoritative_elsewhere`. A reason with control characters is `bad_reason`. Every action can also set `owner`.

## Reopen rules

These are checked on every read, and against the current state before any action applies:

- A fixed or dismissed finding whose recorded evidence differs from the live evidence is `open`, with reason
  `new evidence`.
- A snoozed finding at or after `snooze_until` is `open`, with reason `snooze expired`.

## Authority split

Approvals and incidents keep their real state in their own services (`approvals_api`, `incidents_api`). Findings whose
detector belongs to the families `approval*` (including `approvals-unknown`), `pending-approvals*`, `incident*` and
`open-incidents*` take only `ack` and `assign` here. The family is matched as a case-insensitive prefix. Any other action answers 409 `authoritative_elsewhere`. These annotations never change an
approval or an incident.

## Routes

All three routes are scope class `workspace`. The workspace and the actor come from the credential and the resolved
scope, never from the body. A non-member of the requested workspace gets empty answers on reads and 404 on writes. An
org-wide viewer sees only the workspace named by the request.

- `GET /api/findings/state?keys=k1,k2&ev=e1&ev=e2`
  - Needs `read`.
  - Takes up to 200 keys. `ev` is optional and lines up with `keys`.
  - A malformed key does not fail the batch. It is skipped and listed in `bad_keys`.
  - `bad_keys` echoes the raw keys as sent, cut to 256 characters. A client must treat them as untrusted text and
    never render them as HTML.
  - Returns `{available, workspace, bad_keys, states: {key: {status, owner, reason, until, version, reopened}}}`.
  - On the client, an item whose key is not in `states` keeps its local state, so a local Done is never shown as
    open.
- `POST /api/findings/{key}/action`
  - Needs `write`.
  - Body: `{action, reason?, until? (Unix ms), owner?, evidence, expected_version?}`, at most 4 KiB (413 above that).
  - At most 60 writes per actor per minute (429 above that).
  - The dashboard audit row is written first. If it cannot be written, the answer is 503 `audit_unavailable` and
    nothing changes.
  - The state row and a `cc_finding_audit` row are then written in one transaction, guarded by `version`.
  - A changed row, or a mismatched `expected_version`, answers 409 `stale`.
  - If the state write fails after the audit row was written, a follow-up dashboard audit row
    `finding_<action>_failed` is appended, with `reason=stale` (409) or `reason=db_error` (503). The trail then never
    claims a change that did not happen.
  - The follow-up row is best effort. It is not written when the client cancels the request after the first audit
    row, or when the audit log fails at that moment (a warning is logged instead).
- `GET /api/findings/{key}/history`
  - Needs `read`.
  - Returns the last 200 audit events of the finding in the workspace.

Error bodies are fixed codes. The routes answer 503 `{"error": "findings_state_unavailable", "available": false}` in
three cases: the core has no `findings_op`, there is no database, or the tables are missing. The client then keeps its
own browser state and shows "Saved on this browser only".

## Tables (metrics/schema.sql, additive)

- `cc_finding_state(workspace_id, finding_key, status, owner, reason, snooze_until, evidence, updated_by, updated_at,
  version)`, with primary key `(workspace_id, finding_key)`. The primary key covers every lookup, so there is no
  extra index.
- `cc_finding_audit(id, workspace_id, finding_key, action, from_status, to_status, actor, reason, evidence, at)`.
  It is append-only for the app role: the tenant role gets `SELECT, INSERT` only (`rls.APPEND_ONLY_TABLES`).
  Retention and workspace erase delete on the privileged owner connection, as they do for every table. The index
  `(workspace_id, finding_key, id)` serves the history route.

Both tables are registered in `rls.TENANCY` as `direct`, in `workspace_erase._BY_WORKSPACE` and in
`RETENTION_TABLES`.

## Trust boundary

The client supplies the evidence. The server compares it for equality and stores it, but it cannot tell whether the
evidence is true. A caller with `write` can send stale evidence to keep a finding dismissed, or new evidence to reopen
one. The audit trail records the evidence sent with each change. Evidence is a reminder aid, not a control. Approvals
and incidents, whose state does matter, are decided by their own services.

## Retention

- `cc_finding_audit` follows the install retention setting, by `at`.
- `cc_finding_state` follows it by `updated_at`, with a floor of at least 180 days (`RETENTION_MIN_DAYS`).
- When a state row is purged, the finding shows as open again. A dismissal untouched for longer than the retention
  window resurfaces. This is intended: it fails visible.

## Rulings

- Ruling: approvals and incidents take annotations only (ack, owner). Why: two sources of truth for an approval would
  let a dismissal here look like a decision there. Cost if wrong: an approval reminder cannot be snoozed here (fix:
  allow `snooze` in `transition_key`).
- Ruling: state rows have a 180-day retention floor. Why: with a short retention setting, dismissals would quietly
  come back every month. Cost if wrong: a dismissal untouched for 180 days reappears as open, which fails visible.
- Ruling: there is an `assign` action, and every action also takes an optional `owner`. Why: an owner is an annotation
  without a status change. Cost if wrong: one extra action name.
- Ruling: `/` is not allowed in an entity. Why: the key is one path segment. Cost if wrong: detectors must encode `/`.
- Ruling: only accepted changes are audit-logged, not refusals. Why: a refusal changes no state, and the access
  middleware logs denials. Cost if wrong: refused attempts are not in `cc_finding_audit`.
- Ruling: the rate limit is per process and in memory. Why: the dashboard runs as one process. Cost if wrong: N
  replicas allow N×60 writes per minute.

## Client

- `dashboard/src/ds/findingState.js`: the builders, `readStates` and `sendAction` (both fall back to local),
  `effectiveState` (the server wins), `hidden`, `rowAnnotation`.
- `dashboard/src/components/ds/useFindingState.js`: the hook.
  - Its result is keyed on `workspace|viewer`. On a workspace or user switch it reads as loading and never shows the
    old workspace's states.
  - A change of the item list refetches without resetting.
  - Only the latest request may land (a request counter), so a slow answer for an old scope is dropped.
- The NeedsAttention integration step is in `docs/handoff/findings-state/README.md`.
