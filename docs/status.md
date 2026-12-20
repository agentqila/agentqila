# Status words, platform strip and attention state

## Status vocabulary (dashboard/src/ds/status.js)
Measured, Estimated, Partial, Stale, Unavailable, Not permitted. Only Measured and Estimated read as healthy; a missing,
stale, partial, unavailable or not-permitted read is never an all clear. A list never says "No action needed." while one
of its sources is in any other state (or still loading).

## Platform strip (GET /api/platform/status)
Four separate answers: Live updates (this page's event stream, not platform health), Proxy (reachable, core build matches),
Policy, Recording. Thresholds, decided in `dashboard/platform_status.py`:
- Policy is Stale when the last rules/settings load is older than **15 minutes**, or the loader reports an error.
- Recording is Stale when the oldest outbox record has waited more than **5 minutes**, or the dedup index is not valid.
- A proxy that does not answer within 1 s makes all three Unavailable. The answer is cached for 15 s.

## Attention state (cc.attention.v2:<user>:<workspace>)
Key contract with the findings-state server (branch findings-state): finding key = `detector:entity`; entity characters
`[A-Za-z0-9._:@-]` only; whole key <= 256 bytes; evidence <= 256 bytes (the client hashes above 200). Unsafe values are
made safe stably: a readable prefix of safe characters, '.', and an 8-hex hash of the original (`attention.js safeEntity`).
Approvals without an id use a hash of name + submitted time. Live window counters (guard blocks/warnings, pipeline errors,
cache misses) use power-of-two buckets as evidence, so a small drift keeps Done and a doubling reopens it.

| Client status | Server status | Note |
|---|---|---|
| open / reopen | open | |
| done | fixed | reason "marked done in the UI" |
| snoozed (7 days) | snoozed | until = at + 7 days |
| dismissed | dismissed | |
| (no button) | acknowledged | a client reads it as open |

`ds/attentionServer.js`: `toServerAction(status)` and `fromServerStatus(status)`.

## Stuck alerts (integration note, their branch is not touched here)
Stuck items need a "stuck alerts" entry in `attentionSources` (so a failed read cannot read as all clear), ids
`stuck:<detector>:<subject>` (through `itemId`, so they fit the key contract) and, as evidence, the quiet-start time.
