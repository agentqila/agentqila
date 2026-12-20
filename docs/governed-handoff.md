# Governed handoffs (M1)

When one agent passes context to another, the package is sealed in Rust with a project key, checked on import
(integrity, expiry, project, recipient, replay, blocked set), and then run through the policy controls. The outcome is
`allow`, `redact` or `block`, and every decision leaves a record that holds no content. A runnable example:
`demo/showcases/governed_handoff.py` (allowed, redacted, blocked).

## Turning it on

- `export_context(recipients=[...], labels=[...])` seals a governed package for those agents; `import_context(package)`
  decides it. Without `recipients`, `export_context` still produces the old unsigned package.
- Share one `HandoffGovernance` between the agents of a project (`ContextInterceptor(handoff_governance=gov)`). Without
  one, `default_governance()` is used: project `local`, a random in-memory key.
- `CC_HANDOFF_MODE` is `local` (the default: one person on loopback) or `shared`. Any other value counts as `shared`
  (the stricter reading wins) and logs a warning. `default_governance()` reads it only once, when it first builds the
  process-wide governance; changing the variable later has no effect on it. Pass `deployment=` to
  `HandoffGovernance` to set it explicitly.
- `CC_HANDOFF_KEY_PATH` is the project key file, default `~/.context-compiler/handoff.key`: 64 hex characters (the
  32-byte key), created with user-only permissions on first use. Every process of a project must read the same file.
- Use one `HandoffGovernance` per project per process. The replay and blocked sets are held in memory by each
  instance and are not shared between processes or instances; they are reconciled with the database only when an
  instance starts. Two processes that hold the same project each enforce their own sets until the next restart.

## Persistence needs a persistent key

Give `HandoffGovernance` a sink that stores decisions (`PostgresSink` does) and it rebuilds its replay and blocked sets
from the stored records when it starts. That only works with a key that survives the restart:

- `HandoffGovernance.ephemeral()` and `default_governance()` use a random in-memory key, so packages sealed before a
  restart can no longer be verified after it.
- Losing the key file: every package sealed with it is unverifiable and is blocked; the blocked set keeps its entries but
  new keyed digests will not match the old ones.
- Rotating the key has the same effect: in-flight packages fail the integrity check and the digests that stop blocked
  content coming back no longer match. Rotate only with no packages in flight, and expect the blocked set to start
  over in effect.
- If the stored state cannot be read at start, the governor refuses to start (`RuntimeError: handoff state unreadable`)
  instead of starting with empty sets.
- A decision the database could not store is lost at the next restart: a block may not survive it, and replay
  protection for that package may not survive it either. The WARNING logged for the failed write names the decision
  id.
- Decision ids are keyed digests that include a random 16-byte value drawn when each governor starts, so two
  instances (or two processes) of one project never issue the same id even when their counters coincide.
- A stored replay entry whose expiry lies more than seven days ahead (clock skew, or an altered row) is kept with its
  expiry cut to seven days from the restore and counted (`clamped_replay`); it never stops the governor starting.
- A down database does not stall imports: the audit write waits about 2 seconds for a pooled connection, then the
  import logs a warning, keeps the decision in memory (`HandoffGovernance.records`, the last 10,000) and returns it.

## What M1 protects, and what it does not

- Recipient identity is asserted by the caller. A package names its recipients and the importer passes the recipient
  id; nothing authenticates that the caller is that agent.
- A parent and a child agent on the same machine share trust: they can read the same key file.
- Legacy, unsigned packages (no `version` field) cannot be verified. In `shared` mode they are blocked; in `local`
  mode they are allowed with a warning. They are checked against the replay and blocked sets (a legacy package naming
  blocked content is blocked as `previously_blocked`), but they are never added to either set.
- Secrets never travel. That is a built-in floor: the `secrets` control resolves to at least `redact` and a policy cannot
  override it.
- The sender is trusted for `form` (original or derived) on its own items. A package that says an item is derived
  is believed. Moving `form` into the compile result is planned for a later stage.
- Only content and policy blocks are permanent (`control.*` except `control.unverified`, `original_not_permitted`,
  `verify_failed`, `previously_blocked`). `control.unverified` blocks the one import (shared mode) but is a property
  of the transport, so it adds nothing to the blocked set. Transport failures (`expired`, `recipient_not_listed`, `wrong_project`, `replayed`,
  `malformed_package`, `unsupported_version`, `integrity_failed`, `engine_error`) do not enter the blocked set, so a late
  or misrouted package does not make the content permanently unreceivable.

## Caps and the operator action

- The replay set holds at most 100,000 live entries (`MAX_REPLAY_ENTRIES`). When it is full after pruning, the import
  blocks with `engine_error`; no live entry is evicted.
- The blocked set holds at most 1,000,000 entries (`MAX_BLOCKED_ENTRIES`). When it is full, every import blocks with
  `engine_error` until an operator runs `HandoffGovernance.clear_blocked(actor, reason)`.
- `clear_blocked` needs a named actor and a reason, is audited (a row in `cc_handoff_operator_events` when the sink
  has `emit_handoff_operator_event`; if that write fails nothing is cleared), and weakens the guarantee that blocked
  content never comes back. It never runs on its own.
- The clear persists. The audit row records a watermark, the project's highest decision row id at that moment, and a
  restart restores only block decisions above the latest watermark, so a cleared set stays cleared. It also gives an
  operator a way out when more blocks are stored than the cap allows. The replay set is not affected by a clear.
- Ids (package, recipient, project, agent) may contain `@`, so an id can be an email address. They appear in decision
  records and in the audit tables; do not use personal data as an id.
- A wrong key length is reported as `handoff key must be exactly 32 bytes`; the key bytes are never in the message.

## Records

Decision records (`cc.handoff.decision/1`) hold ids, verdict, reasons with the rule id and rule version, the policy
digest and keyed content digests, never the content. With `PostgresSink` they are stored in `cc_handoff_decisions`
(idempotent on `decision_id`) and operator actions in `cc_handoff_operator_events`.

## Compile cache

The compile cache can be scoped by project plus policy digest (`CacheScope`, `ContextCompiler::with_cache_scope`), so
equal input under another project or policy would not hit. That scope is available but not wired: no caller sets it,
so every compiler uses `CacheScope::local()` today. The cache is in memory and per instance only. A shared or
persistent cache would need a keyed cryptographic hash (the current key is not one), every caller to pass its scope,
and a scope check on every hit before it is safe to use across projects.
