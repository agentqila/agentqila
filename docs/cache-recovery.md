# Provider-cache recovery after a restart: the compile checkpoint

Before this feature, restarting the proxy cost every warm conversation its provider cache. The proxy compresses each
item once and reuses that first result for the item's later copies, so resent history keeps its bytes; that reuse lived
only in memory. After a restart each resent item was compiled again at the level the **current** request's size gives
(the adaptive level moves O0, O1, O2 as a conversation grows) and, for oversized tool output, against the **current**
task. The bytes differed, the provider's prefix cache missed, and the whole conversation was cached again at the write
price.

The compile checkpoint saves the reuse cache's **decisions**, not its results, so a restarted proxy behaves as if its
reuse cache had never been emptied. It is on by default in the proxy.

## What is saved, and what never is

Per compiled item the checkpoint holds:

- a keyed digest of the item's input (and of the settings that decide its bytes),
- the compression level it was first compiled at (O0 to O3),
- the kept sentence positions, when selection by task fired,
- a keyed digest of the bytes that were sent.

Per conversation it holds a keyed scope id, a compatibility fingerprint, timestamps, and the guard's view of the last
call (model id, whether the 1-hour cache was used). It also holds the "recorded once" state that stops the dashboard
counting resent pieces twice after a restart (keyed digests of the pieces).

It **never** holds prompt text, tool output, model output, ciphertext, or an unkeyed hash of any text. All digests are
BLAKE3 in keyed mode with the install's checkpoint key, so without the key they cannot be matched against guessed text.
A scan of the stored bytes for known markers, and for their SHA-256, BLAKE3 and BLAKE2b digests, finds nothing (test
suite, `test_checkpoint_isolation`). The field-by-field list is in [data-map.md](data-map.md).

## Why a saved decision can never send the wrong prefix

The checkpoint can only choose parameters: one of four levels, and a subset of the item's own sentence positions. After
recompiling with them, the proxy checks that the output reproduces the saved keyed digest of the bytes sent before
(the digest is bound to the conversation and workspace). A missing, corrupt, foreign, tampered or outdated entry fails
that check or is not found, and the item is compiled at the current parameters, which is exactly what happens without a
checkpoint; the miss is counted (`pins_mismatched`). The worst case of any checkpoint fault is a cache miss. Fault
behaviour is open to a cold start: a checkpoint problem never refuses or fails a request.

## Where it is stored

| Mode | Store | Location |
|---|---|---|
| Local (single user on loopback) | Journal and snapshot files | `~/.context-compiler/checkpoint/` (`CC_CHECKPOINT_DIR`); directory owner-only (0700, files 0600; on Windows a user-only ACL, checked after it is set). At most 64 MiB. |
| Shared (team server) | Postgres rows in the proxy's own database (`CC_PROXY_DSN`) | Tables `cc_checkpoint_conversations`, `cc_checkpoint_pins`, `cc_checkpoint_seen`. Per workspace at most 2,000,000 pins and 20,000 conversations. |

Shared mode writes to the proxy's own database only, never through a control-plane API, so a hosted control plane
never sees compile state (data-plane state; see [trust-boundaries.md](trust-boundaries.md)). `CC_CHECKPOINT_STORE=file|postgres`
overrides the choice.

## Keys

The checkpoint key is 32 random bytes (64 hex characters).

- Local mode: `CC_CHECKPOINT_KEY` if set, otherwise `~/.context-compiler/checkpoint.key`, created owner-only on first
  start.
- Shared mode: **`CC_CHECKPOINT_KEY` or `CC_CHECKPOINT_KEY_FILE` is required** and is never generated (replicas would
  disagree). Every replica must use the same value, and the same `CC_VAULT_KEY` (vault tokens are part of each item's
  input and are deterministic in that key). Without a key the checkpoint is off with reason `no_key`; a malformed key
  is `bad_key`.
- The key is never logged, stored in a row, or shown in status (status shows only an 8-character fingerprint).
- **Rotating the key** makes every stored digest unverifiable: the next request of each conversation compiles cold once
  (one re-cache) and the checkpoint is rebuilt.

## Defaults and switches

| Setting | Default | Meaning |
|---|---|---|
| `CC_PROXY_CHECKPOINT` | on | `0`, `false`, `no` or `off` turns the proxy's checkpoint off: exactly the earlier behaviour. |
| `CC_CHECKPOINT_STORE` | `file` (local), `postgres` (shared) | Which store. |
| `CC_CHECKPOINT_DIR` | `~/.context-compiler/checkpoint` | Local store directory. |
| `CC_CHECKPOINT_KEY`, `CC_CHECKPOINT_KEY_FILE` | local: key file; shared: required | See Keys. |
| `CC_CHECKPOINT_TTL_S` | 7200 (2 h) | How long after a conversation's last request its entries live. Allowed 600 to 172,800; a value outside is clamped, a non-number gives 7200. |
| `CC_PROXY_DSN` | n/a | Shared mode's database. Without it the checkpoint is off (`no_dsn`). |

The library (`ContextInterceptor`, `cc_wrap`, `auto`) keeps the checkpoint **off** unless you pass
`checkpoint=Checkpoint.open(...)`; library behaviour is otherwise byte-identical. In shared mode a request with no
workspace gets no checkpoint. There is **one `Checkpoint` per process**: the result cache it protects is process-wide, so
opening a second one replaces the first.

## When it is saved, and what a crash loses

Saving is write-behind, off the request path, on a background thread: every **1 second**, or sooner at 2,000 unsaved
items. A final bounded flush (5 s) runs on `/__cc_shutdown`, SIGTERM, SIGINT and process exit. A hard crash (kill -9, OOM
kill, power loss) therefore loses at most about the last **1 second** of new items; those items, and only they, compile
cold after the restart. Everything older is recovered. If the store fails, up to 100,000 unsaved items are kept in
memory, then the oldest are dropped (`pins_dropped`).

## Loading, and the 250 ms deadline

- Local mode reads and verifies the whole store before serving (64 MiB in well under a second; 1.5 million entries in
  about 0.7 s on the development machine).
- Shared mode loads lazily: a conversation's rows are read on its first request after a start, once per process, with a
  **250 ms** deadline (statement and lock timeouts of 250 ms on a pool of 4 reader connections). If the read is slow,
  fails or finds every reader busy, that request is a cold start and the conversation is retried after 5 s (three failed
  reads settle it as cold for the process). The proxy opens its reader connections in the background at startup
  ("prewarm") so the first read after a restart does not spend the deadline on connection setup. Opening makes no
  database round trip: a database that is down means cold starts, never a failed start.

## Compatibility and upgrades

Every record carries a fingerprint of the compiler: the crate version, a pipeline revision number that is bumped by any
change that alters an output, the dictionary and shorthand tables, and the compression gain-gate settings. Records
written by a different fingerprint are ignored and removed. So after an **upgrade that changes the compiler**, each
conversation compiles cold once and is then checkpointed again: one re-cache per conversation, by design. In a rolling
deploy with two compiler versions the old version's rows are removed only after 10 minutes without use; either version
stays correct because of the output check above. Changing the gain gate at run time starts a new epoch the same way.

Two changes in this release also cost a conversation one restart of its prefix:

- **Conversation key.** The key that groups a conversation's requests is a hash of its first message. It
  used to include the `cache_control` annotation Claude Code puts on that message in the first request only, so a
  conversation had one key for request 1 and another for the rest. It now leaves that annotation out. A conversation
  whose first request was keyed before the upgrade is never matched to its old entries, so it starts once more (one
  cache miss).
- **Workspace-keyed reuse scope (shared mode).** Compiled results and the "already compressed" shortcut are now kept per
  workspace and conversation. Two workspaces sending the same text share nothing, including the timing of a hit. As a
  result, in shared mode an item that another workspace or conversation had passed through unchanged is now compiled in
  its own scope, so those items' bytes can differ from earlier releases, once. The local proxy changes the same way,
  once: the checkpoint is on there by default and turns the shortcut off as well, so an item another conversation
  passed through unchanged is compiled in its own conversation's scope. Library users who do not pass `checkpoint=`
  are byte-identical (`CC_PROXY_CHECKPOINT=0` gives the proxy the previous behaviour).

## The restart guard

`/__cc_shutdown` used to answer 409 (with the re-cache cost) whenever a conversation was inside its cache TTL. With the
checkpoint on, it flushes first; if the checkpoint is healthy (open, no open or flush error) and the flush succeeded
within 2 s, the shutdown proceeds with `200 {"shutting_down": true, "checkpoint": "recoverable"}`. The guard still
answers 409 as before when the checkpoint is off, unhealthy, or the flush did not finish in time; `?force=1` restarts
anyway. A conversation restored after a restart is registered with the guard (model, 1-hour cache use, last-call time;
no content), so its first cache check predicts a warm cache instead of "proxy restarted". If the provider still reports
a miss on the first response of a restored conversation, the guard counts it (`restored_misses`).

## Reading `/__cc_status.checkpoint`

Counts and codes only; never a key, id or text.

| Field | Meaning |
|---|---|
| `enabled`, `store` | On or off, and which store. |
| `off_reason` | Why it is off: `disabled` (switch), `no_key`, `bad_key`, `no_dsn`, `permissions`, `locked` (another process holds the local store), `error`, `closed`; or `busy` (with `busy: true`; it is on, but a long flush or load held it for more than 0.25 s, so the counts were not read this time). |
| `key_fp` | First 8 hex characters of the key's fingerprint; compare across replicas. |
| `compat` | The compiler fingerprint in use. |
| `conversations`, `pins`, `dirty` | Entries held in memory and not yet saved. |
| `last_flush_age_s`, `last_flush_error` | Seconds since the last successful save; the last save error, if any. |
| `load_errors`, `flush_errors` | Failed reads and saves. |
| `pins_mismatched` | Saved decisions whose recompiled output did not reproduce the saved digest (compiled cold). |
| `pins_dropped`, `records_corrupt` | Unsaved items dropped under pressure; stored records that failed verification. |
| `restart.state` | `recoverable` (healthy, saved at most 2 s ago), `stale` (healthy, saved longer ago), `unhealthy`. Also `restored`, `restored_hits`, `restored_misses`. |

Each request also gets a content-free trace step `checkpoint` (counts and codes: restored, pinned, mismatched, or
`cold: <reason>`).

### The command line

```
agentqila checkpoint status [--json] [--store file|postgres] [--dir DIR] [--dsn DSN] [--namespace proxy]
agentqila checkpoint clear  [--yes] [--yes-delete-shared] [--workspace ID]
```

`status` reads the store **without the key** (even while a proxy holds it), so its numbers come from the record framing
and are **unverified**: a forged file can change them, but never reaches a running process, which verifies every
record when it opens the store. `clear` empties the store after confirmation (`--yes` skips it) and is refused while a
proxy holds the local store. The shared store is cleared only with `--yes-delete-shared`, and then needs the replicas'
key (`CC_CHECKPOINT_KEY` or `CC_CHECKPOINT_KEY_FILE`); `--workspace` deletes one workspace's rows. After a clear every
conversation starts cold once.

## Across replicas (scale-out)

Behind a load balancer that spreads one conversation's requests over several proxy replicas (round robin is fine;
affinity is not required), each replica keeps its own result cache, so the checkpoint carries the reuse decisions
between them per request:

- **Read-through.** Before compiling, a replica finds the request's items it has neither compiled nor pinned and
  reads only their pins (and the conversation's record-once rows, when another replica wrote them since) in one read
  of the loader pool, with the same 250 ms deadline. Outside the compression lock.
- **Write-through.** Right after compiling, the replica writes the request's new pins and record-once rows on a
  dedicated thread and connection while the upstream call runs, and the response waits at most 250 ms for that write
  before its status line (in practice not at all: the upstream call is slower).
- **The bound.** A client that sends its next request after receiving the previous response's headers gets
  byte-identical bytes on any replica, and resent pieces are recorded once. Concurrent requests of one conversation
  (parallel subagents) may compile one item twice: the first writer wins in the store, at worst a cache miss.
- **Switch.** `CC_CHECKPOINT_SYNC`: `auto` (default; on while the last shared tick saw more than one live proxy),
  `always`, `off`. With one replica nothing changes: no extra statement per request.
- **Faults.** A failed or slow read compiles cold (`readthrough_errors`); a failed or late write is retried by the
  1 s flusher (`writethrough_errors`, `writethrough_late`). No request fails. Items whose level or task changed
  while the database was unreachable can keep two results (one per replica) until their result-cache entry ages
  out; everything else recovers when the link returns.
- **Connections.** One more per replica (the write-through writer): 4 loaders, the flusher and the write-through.
- **Status.** `/__cc_status.checkpoint.sync`: `mode`, `active` and the counters above, plus `readthrough_reads`,
  `readthrough_skipped`, `writethrough_writes`.

## Limits and known gaps

- **Retention.** Entries expire `CC_CHECKPOINT_TTL_S` after a conversation's last request (2 h by default, beyond the
  longest provider cache lifetime in use, 1 h). Per conversation at most 50,000 items (further items are not saved,
  counted); in memory at most 20,000 conversations and about 64 MiB. In Postgres the caps are enforced by a sweeper
  every 5 minutes, one replica at a time. Deleting a workspace deletes its rows (cascade).
- **Replicas.** Rows are written first-writer-wins, so replicas never fight and a replica adopts what is stored. With
  more than one live proxy replica the pins also travel per request (see "Across replicas" below); with
  `CC_CHECKPOINT_SYNC=off` a pin written by one replica less than a second before another replica serves the
  conversation's next request can be missed.
- **Guard state.** Turn-sticky rule edits (for example `switch_model`, `add_note` "done (turn)") and runaway counters
  start fresh after a restart.
- **Telemetry spans.** A restart opens a new conversation span and re-opens spans for resent `tool_use` blocks
  (telemetry only, not bytes).
- **Embedded SDK.** Out of scope for this release. The interceptor accepts `checkpoint=` in any process; enabling it
  for embedded Python is a later configuration step.
- **Trace rows.** Trace rows carry the conversation key as an unkeyed hash of the first message (existing behaviour,
  not checkpoint data). Keying it is carried to the scale-out isolation work. Row-level security policies for the three
  new tables are likewise part of that work (their columns are ready).
- **Toolchain.** The `cc-checkpoint` crate needs Rust 1.89 or newer (it uses the standard library's file locks);
  CI and local builds use 1.97.

## The measure, and its latest result

The success measure: on a recorded corpus of 60 Claude-Code-shaped conversations, replayed against a fake provider
that reports cache reads from **prefix identity**, restarting the real proxy (as a subprocess) in the middle, at least
**95 %** of conversations must read the cached history on their first request after the restart with the checkpoint
on, and at most **50 %** with it off (so the corpus demonstrably exercises the problem).

"Read the history" is defined as `cache_read_input_tokens` greater than the tokens of the forwarded tools and system
blocks. Claude Code puts a breakpoint on the system block, which the proxy forwards unchanged, so a bare
"cache read > 0" is 100 % after a restart with or without the checkpoint; the raw rate is reported next to the gate.

Run `python scripts/measure_cache_recovery.py --mode both` (needs the test Postgres for shared mode). Result,
2026-10-23, after the conversation-key fix:

| Run | Local | Shared |
|---|---|---|
| Control (no restart) | 100 % | 100 % |
| Checkpoint on, graceful restart | 100 % | 100 % |
| Checkpoint on, crash after 1.5 s idle | 100 % | 100 % |
| Checkpoint on, crash with no idle (reported, not gated) | 96.7 % | 100 % |
| Checkpoint off, graceful restart (baseline) | 40.0 % | 36.7 % |

In the graceful and idle-crash runs the forwarded request bodies matched the control run's (measured before the
conversation-key fix, and the gates were unchanged after it), and the guard predicted a warm cache for 56 of 60 conversations (local) and 53 to 55 of 60 (shared; the rest are the second
conversation of a pair that shares its first message's key by design).
