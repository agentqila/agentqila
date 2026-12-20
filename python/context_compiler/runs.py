"""Runs: one Claude Code session (or one conversation, for other clients) and its subagent runs.

The logic lives in Rust (crates/cc-runs, exposed as ``context_compiler._core``); this module keeps the public
names and the SQL. Identity comes from each Messages request, read-only (nothing sent upstream changes):

- run_id = the Claude Code session id when the request carries one, else uuid5 of the proxy's
  conversation key, so other clients still form runs.
- A request whose first user message equals the prompt of a Task/Agent tool_use seen earlier is a
  subagent run: run_id = uuid5(session run id, tool_use_id), parent_run_id = the session run.
  Spawns are scoped: a request with a session id only links to spawns issued inside that same
  session; a request without one only links to spawns of runs that had no session id either
  (prompt-only matching among those, since other clients give us nothing better).
- A turn starts at a request that carries tools and whose last message is user text that differs
  from the prompt that started the run's previous turn (a shorter history after /compact still starts
  a turn), or repeats it in a history of another length (more user/assistant messages than at that
  turn's start: the user typed the same text again after a reply, e.g. "ok" twice; fewer: after
  /compact). The same prompt with the same message count is the same request sent again, a retry (RunContext.retry, counted in cc_runs.retries and flagged on the
  request's usage_record trace row). Subagent requests carry the parent's turn (the turn that spawned them).

State is in memory and bounded. After a proxy restart a session keeps its run id and its turn numbering
continues: the first main request of a session in the new process that ends in a human prompt places the
numbering from the history (its number of human prompts) and, when a turn_seed is given (db_turn_seed), never
below the highest turn already stored for the run: that prompt is always a new turn, max(stored + 1, prompts),
even when it is the stored last turn's prompt sent again (a gap is harmless, a merge is not). Tool-loop
requests before it only raise the turn to max(turn, prompts) and leave it unplaced (a still-running subagent's
request, filed under the root after a restart, must not fix the root's numbering). Turns never decrease. Two
parallel subagents with byte-identical prompts in one session merge into one child run.
Text is hashed and redacted outside the lock; the lock only guards dictionary updates.
"""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import re
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from context_compiler import _core
from context_compiler.secret_redact import redact_secrets  # noqa: F401  (used by run_delta below)

logger = logging.getLogger("context_compiler.runs")

#: The `_core` symbols this module (and runs_turn_repair) needs. A stale extension built before them fails here, at
#: import, instead of in the middle of a request.
_CORE_SYMBOLS = ("RunIdentity", "runs_agent_label", "runs_canonical_uuid", "runs_chat_length", "runs_child_run_id",
                 "runs_conversation_key", "runs_conversation_key_for_runtime", "runs_fallback_run_id",
                 "runs_is_user_text", "runs_last_chat_index", "runs_message_texts", "runs_prompt_key",
                 "runs_repair_plan", "runs_session_id", "runs_strip_reminders", "runs_title",
                 "runs_classify_prompt", "runs_run_origin", "runs_run_origin_reason", "runs_path_merge", "runs_repair_title", "runs_fallback_title")
_missing = [n for n in _CORE_SYMBOLS if not hasattr(_core, n)]
if _missing:
    raise ImportError(f"context_compiler._core ({getattr(_core, '__file__', '?')}) is stale: it lacks the run "
                      f"identity symbols {', '.join(_missing)}; rebuild it with `python dev_build_core.py` "
                      "(in the python/ directory)")
del _missing

#: Fixed namespace of fallback run ids. Never change it: live and backfilled rows must agree.
RUN_NAMESPACE = uuid.UUID("2b7f6c1e-4d3a-5e8b-9f10-6c5d4e3b2a19")
#: Lower-case request headers carrying the Claude Code session id (confirmed on a live request).
SESSION_HEADERS = ("x-claude-code-session-id",)
SUBAGENT_TOOLS = ("Task", "Agent")
_AGENT_NAME_LEN = 200    # cc_runs.agent_name VARCHAR(200)
_AGENT_TYPE_LEN = 64     # cc_runs.agent_type VARCHAR(64)


def canonical_uuid(value: Any) -> Optional[str]:
    """Trimmed, lower-cased hyphenated UUID text from a str or bytes (latin-1); None for anything else."""
    return _core.runs_canonical_uuid(value)


def session_id_from_request(headers: Iterable, data: Any) -> Optional[str]:
    """Claude Code session id from a session header or metadata.user_id. None if absent or malformed.
    Header names/values may be str or bytes. Never raises."""
    return _core.runs_session_id(headers, data)


def fallback_run_id(conv_key: str) -> str:
    return _core.runs_fallback_run_id(conv_key)


def child_run_id(parent_run_id: str, tool_use_id: str) -> str:
    """uuid5 of a parent run id and a tool_use id. ValueError when the parent is not a UUID."""
    rid = _core.runs_child_run_id(parent_run_id, tool_use_id)
    if rid is None:
        raise ValueError("badly formed hexadecimal UUID string")
    return rid


def strip_reminders(text: Any) -> str:
    """Remove <system-reminder>...</system-reminder> blocks. Linear: an opening tag with no closing
    tag after it ends the stripping (the rest is kept as is). "" for a non-str."""
    return _core.runs_strip_reminders(text)


def message_texts(msg: Any) -> list:
    """Non-empty text pieces of a message (its string, or its text blocks), reminders removed."""
    return _core.runs_message_texts(msg)


def is_user_text(msg: Any) -> bool:
    """A human prompt: a user message with text and no tool_result."""
    return _core.runs_is_user_text(msg)


def last_chat_message(messages: Any) -> Any:
    """Last user/assistant message, skipping trailing messages of any other role. Claude Code 2.1.x
    ends `messages` with a role "system" message, so `messages[-1]` is not the prompt."""
    i = _core.runs_last_chat_index(messages)
    return None if i is None else messages[i]


def chat_length(messages: Any) -> int:
    """Number of user/assistant messages (Claude Code 2.1.x's trailing role "system" message is not one)."""
    return _core.runs_chat_length(messages)


def prompt_key(text: str) -> str:
    """sha256 (first 32 hex chars) of the reminder-stripped text."""
    return _core.runs_prompt_key(text)


def conversation_key(messages: Any) -> str:
    """The proxy's conversation key: first 16 hex chars of sha256 of the JSON (sorted keys) of the first
    message's content."""
    return _core.runs_conversation_key(messages)


def conversation_key_of(family: str, data: Any) -> str:
    """The proxy's conversation key of a request in `family` (C3 R3 CT17): `anthropic`, conversation_key of its
    messages (the first message); `openai_chat`, the same key of the first message that is not `system` or
    `developer` (cc_shape.conversation_key_input), so cache_control never moves it either."""
    if family == "anthropic":
        return conversation_key(data.get("messages", []) if isinstance(data, dict) else [])
    content = json.loads(_core.shape_conversation_key_input(family, json.dumps(data, separators=(",", ":"))))
    return conversation_key([{"content": content}])


def conversation_key_for_runtime(messages: Any) -> str:
    """The in-process interceptor's conversation key: conversation_key of the first non-system message (OpenAI-style
    input starts with the system message, which many conversations share). The proxy keeps conversation_key."""
    return _core.runs_conversation_key_for_runtime(messages)


def agent_label(inp: Any) -> tuple:
    """(name, type) of a Task/Agent tool_use input: its `description` (whitespace collapsed, secrets redacted,
    at most 200 chars) and `subagent_type` (at most 64 chars). "" for a missing or non-string value."""
    return _core.runs_agent_label(inp)


def title_of(msg: Any) -> str:
    """Title text of a message: whitespace collapsed, secrets redacted (before truncation, so a
    cut-off secret can't slip through), at most 400 chars."""
    return _core.runs_title(msg)


def classify_prompt(msg: Any) -> tuple:
    """(kind, sender) of a user message: human | agent_message | continued | notification | command_output |
    hook | nudge | unknown; the sender is a cross-session message's `from` name. Labels only, never text."""
    return _core.runs_classify_prompt(msg)


def human_turn(messages: Any) -> Optional[tuple]:
    """(index, reminder-stripped text) of the human turn: the last user message with text, no tool_result and a
    `human` prompt kind (machine prompts and agent messages skipped), or None. The Rust rule (cc_runs::text)."""
    return _core.runs_human_turn(messages)


def turn_task(messages: Any, is_subagent: bool = False) -> tuple:
    """(task text, prompt kind) for BM25 compression and CBE: the human turn's stripped text ("" when there is
    none) and who wrote the instruction (human | agent_message | subagent | notification | ... | none)."""
    return _core.runs_turn_task(messages, bool(is_subagent))


def run_origin(kind: str, sender: str, is_subagent: bool, client: str) -> tuple:
    """(origin, sender) of a run: human | agent_message | subagent | script | unknown (the Rust rule)."""
    return _core.runs_run_origin(kind or "", sender or "", bool(is_subagent), client or "")


def run_origin_reason(kind: str, sender: str, is_subagent: bool, client: str) -> str:
    """Why a run's origin is `unknown` (continued | hook | notification | nudge | no_prompt); "" when it is decided
    (the Rust rule, from the same inputs as run_origin)."""
    return _core.runs_run_origin_reason(kind or "", sender or "", bool(is_subagent), client or "")


def merge_path(current: Optional[str], new: Optional[str]) -> Optional[str]:
    """The path a run has after one more request (the Rust rule; the cc_runs upsert applies the same rule in SQL)."""
    return _core.runs_path_merge(current, new)


def repair_title(stored: str, client: str, started_epoch_s: int) -> Optional[str]:
    """The title a stored run title should have, or None when it is already good (Rust rule)."""
    return _core.runs_repair_title(stored or "", client or "", int(started_epoch_s))


def fallback_title(client: str, started_epoch_s: int) -> str:
    """'<client> session · Oct 14 10:30' (UTC) for a run with no human text."""
    return _core.runs_fallback_title(client or "", int(started_epoch_s))


@dataclass
class RunContext:
    run_id: str
    parent_run_id: Optional[str]
    tool_use_id: str
    session_id: str
    turn_seq: int
    new_turn: bool
    first_request: bool
    title: str
    counted: bool = True
    #: First counted request on this model in this run: a cold start, so a cache write is no miss.
    first_for_model: bool = False
    #: The run's current turn prompt sent again with the turn start's message count (a retry;
    #: root runs, counted only).
    retry: bool = False
    #: Subagent runs: the spawning Task/Agent call's `description` and `subagent_type` ("" otherwise).
    agent_name: str = ""
    agent_type: str = ""
    #: Kind of this turn's prompt (classify_prompt) and a cross-session sender; "" when no turn starts here.
    prompt_kind: str = ""
    prompt_sender: str = ""
    #: This request starts a human turn (a typed prompt; machine prompts start no turn, agent messages start an
    #: agent turn). Root runs: human turns and agent_message turns so far (turn_seq counts both).
    human_turn: bool = False
    human_turns: int = 0
    agent_turns: int = 0


#: Where a run's turn numbering stopped: the highest of cc_runs.turns and the turn_seq stored on its rows (rows of
#: earlier processes that reused turn numbers can be above cc_runs.turns, or below it).
TURN_BASE_SQL = """SELECT GREATEST(
    COALESCE((SELECT turns FROM cc_runs WHERE run_id = %(r)s::uuid), 0),
    COALESCE((SELECT MAX(turn_seq) FROM cc_llm_usage WHERE run_id = %(r)s::uuid), 0),
    COALESCE((SELECT MAX(turn_seq) FROM cc_trace_steps WHERE run_id = %(r)s::uuid), 0))"""


def db_turn_seed(connect: Callable) -> Callable[[str], Optional[int]]:
    """A RunIdentity turn_seed reading TURN_BASE_SQL. `connect` returns a context-managed connection; the read is
    bounded to 1 s and rolled back. Non-UUID run ids (never stored) answer None without a query."""
    def seed(run_id: str) -> Optional[int]:
        try:
            uuid.UUID(str(run_id))
        except ValueError:
            return None
        with connect() as conn:
            try:
                conn.execute("SET LOCAL statement_timeout = '1s'")
                row = conn.execute(TURN_BASE_SQL, {"r": str(run_id)}).fetchone()
                return int(row[0] or 0) if row else None
            finally:
                conn.rollback()
    return seed


class RunIdentity:
    """Maps each request to its run, turn and (for subagents) parent run. Thread-safe and bounded (Rust)."""

    def __init__(self, max_tracked: int = 10_000, turn_seed: Optional[Callable[[str], Optional[int]]] = None):
        """`turn_seed(run_id)`: the highest turn already recorded for a run (by an earlier proxy process), so a
        restart continues the numbering instead of reusing turn 1, 2, ... Asked once per run per process, outside
        the lock; None, a non-int result or an exception = no stored turn (the history's prompt count decides)."""
        self._core = _core.RunIdentity(max(1, int(max_tracked)), turn_seed)

    def resolve(self, headers: Iterable, data: Any, conv_key: str, count: bool = True,
                is_main: Optional[bool] = None, workspace: Optional[str] = None) -> RunContext:
        """Run of one request. `count=False` (count_tokens) links without counting a request or turn.
        `is_main` defaults to "the body has tools". `workspace` other than None/"ws_default" scopes the run to
        that workspace (one session in two workspaces gives two runs)."""
        return RunContext(**self._core.resolve(headers, data, conv_key, count, is_main, workspace))

    def note_spawns(self, run_id: str, blocks: Iterable) -> None:
        """Remember Task/Agent tool_use blocks issued by `run_id` so the subagent's first request links
        to them. Fed with request history, streamed tool_use blocks and JSON responses. Never raises."""
        self._core.note_spawns(run_id, blocks)


# ── OpenAI Responses (C3 R4 RA36 / RA37) ──────────────────────────────────────────────────────────────────────────────
#: Response ids remembered per process (the table behind it holds the rest for 30 days).
RESPONSE_CHAIN_LRU = 100_000
#: A chain row older than this is ignored by readers and pruned by writers (OpenAI's default retention).
RESPONSE_CHAIN_TTL_DAYS = 30
_CHAIN_TIMEOUT_MS = 1_000
_CHAIN_PRUNE_EVERY = 500
_CHAIN_PRUNE_BATCH = 1_000


def response_hash(response_id: str) -> bytes:
    """The first 16 bytes of the SHA-256 of a response id: all the chain map ever keeps of it."""
    return hashlib.sha256(str(response_id).encode("utf-8", "surrogatepass")).digest()[:16]


def responses_run_view(data: Any) -> dict:
    """`{conversation, previous_response_id, key_input, messages}` of a Responses create (Rust, RA36 / RA37): the ids,
    the value the first-user-text key hashes, and the input as chat-shaped messages for the run tracker (a tool-output
    -only input is not a human prompt, so it continues the turn)."""
    return json.loads(_core.responses_run_view(json.dumps(data, separators=(",", ":"), ensure_ascii=False)))


class ResponseChain:
    """The chain map (RA36): reply id -> (conversation key, run id), per workspace. An in-process LRU
    (RESPONSE_CHAIN_LRU ids) in front of the content-free table `cc_response_chain` when a pool is given: read-through
    on a miss, write-through on a reply, so another replica agrees. A database that fails costs the chain, never the
    request: reads answer None (the follow-up keys on its own hash), writes are dropped. Only hashes are stored and
    logged."""

    def __init__(self, pool: Any = None, capacity: int = RESPONSE_CHAIN_LRU):
        self._pool = pool
        self._cap = max(1, int(capacity))
        self._lru: "collections.OrderedDict[tuple, tuple]" = collections.OrderedDict()
        self._lock = threading.Lock()
        self._writes = 0

    def _remember(self, key: tuple, value: tuple) -> None:
        with self._lock:
            self._lru[key] = value
            self._lru.move_to_end(key)
            while len(self._lru) > self._cap:
                self._lru.popitem(last=False)

    def get(self, workspace: Optional[str], response_id: str) -> Optional[tuple]:
        """(conversation key, run id) of the conversation a reply id belongs to, or None (unknown, expired, or the
        table unreachable)."""
        ws = workspace or ""
        key = (ws, response_hash(response_id))
        with self._lock:
            hit = self._lru.get(key)
            if hit is not None:
                self._lru.move_to_end(key)
                return hit
        if self._pool is None or not ws:
            return None
        try:
            with self._pool.connection(timeout=2.0) as conn:
                with conn.transaction():
                    conn.execute(f"SET LOCAL statement_timeout = {_CHAIN_TIMEOUT_MS}")
                    row = conn.execute(
                        "SELECT conv_key, run_id FROM cc_response_chain WHERE workspace_id = %s AND response_hash = %s"
                        f" AND created_at > NOW() - INTERVAL '{RESPONSE_CHAIN_TTL_DAYS} days'",
                        (ws, key[1])).fetchone()
        except Exception as e:
            logger.debug("response chain not read: %s", type(e).__name__)
            return None
        if row is None:
            return None
        value = (bytes(row[0]).decode("ascii", "replace"), str(row[1]))
        self._remember(key, value)
        return value

    def put(self, workspace: Optional[str], response_id: str, conv_key: str, run_id: str) -> None:
        """A reply's id joins its conversation's chain (first writer wins). Never raises."""
        if not response_id or not conv_key or not run_id:
            return
        ws = workspace or ""
        key = (ws, response_hash(response_id))
        self._remember(key, (conv_key, run_id))
        if self._pool is None or not ws:
            return
        try:
            with self._pool.connection(timeout=2.0) as conn:
                with conn.transaction():
                    conn.execute(f"SET LOCAL statement_timeout = {_CHAIN_TIMEOUT_MS}")
                    conn.execute(
                        "INSERT INTO cc_response_chain (workspace_id, response_hash, conv_key, run_id) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (workspace_id, response_hash) DO NOTHING",
                        (ws, key[1], conv_key.encode("ascii", "replace")[:16].ljust(16, b"0"), run_id))
                    self._writes += 1
                    if self._writes % _CHAIN_PRUNE_EVERY == 0:
                        conn.execute(
                            "DELETE FROM cc_response_chain WHERE ctid IN (SELECT ctid FROM cc_response_chain "
                            f"WHERE created_at < NOW() - INTERVAL '{RESPONSE_CHAIN_TTL_DAYS} days' "
                            f"LIMIT {_CHAIN_PRUNE_BATCH})")
        except Exception as e:
            logger.debug("response chain not written: %s", type(e).__name__)


def responses_conversation_key(chain: Optional[ResponseChain], headers: Iterable, data: Any,
                               workspace: Optional[str]) -> str:
    """The conversation key of a Responses create (RA36), in this order: the `X-CC-Conversation` header; else the
    `conversation` id; else the chain map's key for `previous_response_id` (an id the map does not know, expired or
    from another install, keys on the hash of that id, so its own follow-ups still chain); else the first user text of
    `input` (system and developer messages skipped). Every id is hashed into the key; none is kept."""
    convs = {str(v).strip() for k, v in headers
             if str(k).lower() == "x-cc-conversation" and str(v).strip()}
    if len(convs) == 1:
        return conversation_key([{"content": "x-cc-conversation:" + next(iter(convs))}])
    view = responses_run_view(data)
    if view.get("conversation"):
        return conversation_key([{"content": "conversation:" + view["conversation"]}])
    prev = view.get("previous_response_id")
    if prev:
        found = chain.get(workspace, prev) if chain is not None else None
        return found[0] if found else conversation_key([{"content": "previous_response_id:" + prev}])
    return conversation_key([{"content": view.get("key_input")}])


#: Run table (with its indexes: free to build, the table starts empty) and the run columns on existing
#: tables, additive and guarded. Applied by metrics/schema.sql at proxy start and by the dashboard at
#: start. Indexes on the existing (large) tables are not here: see RUN_INDEX_STATEMENTS.
#: Both callers execute it inside a transaction (psycopg's implicit BEGIN), so SET LOCAL applies to it.
RUN_TABLES_SQL = """
-- Run block: wait at most 5 s for a table lock instead of queueing behind a long transaction
-- (and blocking every writer queued behind us). LOCAL: ends with this transaction.
SET LOCAL lock_timeout = '5s';
-- Runs (docs/superpowers/specs/2026-10-10-run-centric-dashboard-design.md): one row per Claude Code
-- session (or conversation) and per subagent run, with running totals added per request.
CREATE TABLE IF NOT EXISTS cc_runs (
    run_id                UUID PRIMARY KEY,
    parent_run_id         UUID,
    tool_use_id           VARCHAR(64) NOT NULL DEFAULT '',
    session_id            VARCHAR(64) NOT NULL DEFAULT '',
    client                VARCHAR(32) NOT NULL DEFAULT '',
    provider              VARCHAR(32) NOT NULL DEFAULT '',
    title                 VARCHAR(200) NOT NULL DEFAULT '',
    cwd                   TEXT NOT NULL DEFAULT '',
    model                 VARCHAR(100) NOT NULL DEFAULT '',
    models                JSONB NOT NULL DEFAULT '{}',
    started_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    requests              INTEGER NOT NULL DEFAULT 0,
    turns                 INTEGER NOT NULL DEFAULT 0,
    input_tokens          BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens     BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens    BIGINT NOT NULL DEFAULT 0,
    cache_write_1h_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens         BIGINT NOT NULL DEFAULT 0,
    cost_usd              DOUBLE PRECISION NOT NULL DEFAULT 0,
    cache_misses          INTEGER NOT NULL DEFAULT 0,
    miss_cost_usd         DOUBLE PRECISION NOT NULL DEFAULT 0,
    warned                INTEGER NOT NULL DEFAULT 0,
    blocked               INTEGER NOT NULL DEFAULT 0,
    errors                INTEGER NOT NULL DEFAULT 0,
    compression_tokens_saved BIGINT NOT NULL DEFAULT 0,
    compression_tokens_added BIGINT NOT NULL DEFAULT 0,
    compression_usd_saved    DOUBLE PRECISION NOT NULL DEFAULT 0,
    compression_approx_requests INTEGER NOT NULL DEFAULT 0,
    retries               INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON cc_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_parent ON cc_runs(parent_run_id);
CREATE INDEX IF NOT EXISTS idx_runs_cost ON cc_runs(cost_usd DESC);
-- Run Advisor: fixes the user marked applied (docs/superpowers/specs/2026-10-12-run-advisor-design.md).
-- finding_key = rule || ':' || discriminator (advisor.finding_key).
CREATE TABLE IF NOT EXISTS cc_advisor_actions (
    finding_key   VARCHAR(240) PRIMARY KEY,
    rule          VARCHAR(32) NOT NULL,
    discriminator VARCHAR(200) NOT NULL DEFAULT '',
    applied_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id        UUID,
    note          VARCHAR(500) NOT NULL DEFAULT ''
);
-- Runaway guard (docs/superpowers/specs/2026-10-12-runaway-guard-design.md): warnings and blocks, written off the
-- request path by the proxy; root_run_id lets a session's events be read in one index scan.
CREATE TABLE IF NOT EXISTS cc_guard_events (
    id            BIGSERIAL PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id        UUID,
    root_run_id   UUID,
    request_id    UUID,
    kind          VARCHAR(32) NOT NULL,
    action        VARCHAR(8) NOT NULL,
    message       TEXT NOT NULL DEFAULT '',
    usd           DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_guard_events_created ON cc_guard_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_guard_events_run ON cc_guard_events(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_guard_events_root ON cc_guard_events(root_run_id, created_at);
-- Guard limits the user changed on the dashboard (one row per limit; defaults live in context_compiler.guard).
CREATE TABLE IF NOT EXISTS cc_guard_settings (
    scope         VARCHAR(32) PRIMARY KEY,
    warn          DOUBLE PRECISION,
    block         DOUBLE PRECISION,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Runs the user stopped from the dashboard (a root stops its whole session); deleting the row resumes it.
CREATE TABLE IF NOT EXISTS cc_guard_stops (
    run_id        UUID PRIMARY KEY,
    stopped_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note          VARCHAR(200) NOT NULL DEFAULT ''
);
-- Guard rules (cc-rules): one row per rule (the full rule JSON in `rule`; id/version/builtin/updated_* are the row's own),
-- notification channels, and a log of every rule firing. Additive only.
CREATE TABLE IF NOT EXISTS cc_rules (
    id            TEXT PRIMARY KEY,
    rule          JSONB NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    builtin       BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cc_rule_channels (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    config        JSONB NOT NULL DEFAULT '{}',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_rule_firings (
    id            BIGSERIAL PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rule_id       TEXT NOT NULL,
    rule_version  INTEGER NOT NULL DEFAULT 1,
    run_id        UUID,
    root_run_id   UUID,
    request_id    TEXT NOT NULL DEFAULT '',
    trigger       TEXT NOT NULL DEFAULT '',
    mode          TEXT NOT NULL DEFAULT '',
    matched       JSONB NOT NULL DEFAULT '{}',
    actions       JSONB NOT NULL DEFAULT '[]',
    outcome       TEXT NOT NULL DEFAULT ''
);
-- Small key/value notes of the rules subsystem (key 'migration': when guard settings were migrated, what was skipped).
CREATE TABLE IF NOT EXISTS cc_rule_meta (
    key           TEXT PRIMARY KEY,
    value         JSONB NOT NULL DEFAULT '{}',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_rule_firings_root ON cc_rule_firings(root_run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_rule_firings_rule ON cc_rule_firings(rule_id, created_at);
-- The dashboard's 7-day counts and the first firing (where the old guard events end).
CREATE INDEX IF NOT EXISTS idx_rule_firings_created ON cc_rule_firings(created_at);
-- Run keys on fact tables, and the cc_spans columns that used to exist only in init-db.sql.
-- Guarded (per schema) so a normal start takes no table lock once the columns exist.
-- cc_guardrail_events gets the columns too, written by the interceptor guardrail hook via emit_guardrail.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['cc_telemetry', 'cc_llm_usage', 'cc_trace_steps', 'cc_cbe_evaluations',
                             'cc_guardrail_events', 'cc_prompt_usage', 'cc_ask_first_events'] LOOP
        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = t)
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                           AND table_name = t AND column_name = 'run_id') THEN
            EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS run_id UUID', t);
        END IF;
        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = t)
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                           AND table_name = t AND column_name = 'turn_seq') THEN
            EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS turn_seq INTEGER', t);
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'parent_span_id') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS parent_span_id UUID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'conversation_id') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS conversation_id VARCHAR(255) DEFAULT '';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'kind') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS kind VARCHAR(20) DEFAULT 'run';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'name') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS name VARCHAR(255) DEFAULT '';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'run_id') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS run_id UUID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'turn_seq') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS turn_seq INTEGER;
    END IF;
    -- Compression savings per run (tokens removed by AQ's pipeline, est. $ at the blended input price).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'compression_usd_saved') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS compression_tokens_saved BIGINT NOT NULL DEFAULT 0,
                            ADD COLUMN IF NOT EXISTS compression_tokens_added BIGINT NOT NULL DEFAULT 0,
                            ADD COLUMN IF NOT EXISTS compression_usd_saved DOUBLE PRECISION NOT NULL DEFAULT 0;
    END IF;
    -- Requests whose savings the backfill estimated from older per-component trace rows (live deltas add 0).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'compression_approx_requests') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS compression_approx_requests INTEGER NOT NULL DEFAULT 0;
    END IF;
    -- Requests that re-sent the run's current turn prompt (runs.RunContext.retry).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'retries') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS retries INTEGER NOT NULL DEFAULT 0;
    END IF;
    -- Subagent runs: the spawning Task/Agent call's description and subagent_type (runs.agent_label).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'agent_name') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS agent_name VARCHAR(200) NOT NULL DEFAULT '',
                            ADD COLUMN IF NOT EXISTS agent_type VARCHAR(64) NOT NULL DEFAULT '';
    END IF;
    -- Rule tags a run carries (guard rules with the tag action).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'tags') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';
    END IF;
    -- Who started the run (runs.run_origin): human | agent_message | subagent | script | unknown, plus the
    -- sender's name for an agent message. Labels only, never message text.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'origin') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS origin VARCHAR(24) NOT NULL DEFAULT 'unknown',
                            ADD COLUMN IF NOT EXISTS origin_sender VARCHAR(64) NOT NULL DEFAULT '';
    END IF;
    -- The content privacy mode the run ran under (privacy_mode.py): standard | encrypted | sealed. A label only.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'privacy_mode') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS privacy_mode VARCHAR(12) NOT NULL DEFAULT 'standard';
    END IF;
    -- Which way in (runs.path): proxy | embedded | gateway | hybrid. Set when the run is written; NULL on runs written
    -- before the label existed (shown as 'not recorded', never guessed).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'path') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS path VARCHAR(12);
    END IF;
    -- How the usage rows of an embedded run were uploaded (trust data): signed | unsigned | mixed (an unsigned batch makes it
    -- mixed). NULL on proxy runs and on runs written before the column existed.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'ingest_trust') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS ingest_trust VARCHAR(10);
    END IF;
    -- Why an origin stayed 'unknown' (runs.run_origin_reason): continued | hook | notification | nudge | no_prompt.
    -- Set going forward only; NULL on older rows and on decided origins. Adding it also runs the one-time legacy
    -- clean-up: runs that started before the first classified run have origin 'unknown' only because the origin column
    -- was added with that default; they become 'legacy' (and an empty client 'legacy'). A real client name is kept.
    -- The boundary is read from the data, so a fresh install (no classified run yet) changes nothing, and the block
    -- never runs again once the column exists.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'origin_reason') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS origin_reason VARCHAR(16),
                            ADD COLUMN IF NOT EXISTS client VARCHAR(32) NOT NULL DEFAULT '';  -- the clean-up below reads it
        UPDATE cc_runs SET origin = 'legacy', client = CASE WHEN client = '' THEN 'legacy' ELSE client END
        WHERE origin = 'unknown'
          AND started_at < (SELECT MIN(started_at) FROM cc_runs WHERE origin NOT IN ('unknown', 'legacy'));
    END IF;
    -- Who wrote the instruction a CBE evaluation was judged against (runs_human_turn_prompt): human |
    -- agent_message | subagent | notification | ... | none. A label only, never message text; NULL on older rows.
    IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema()
               AND table_name = 'cc_cbe_evaluations')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                       AND table_name = 'cc_cbe_evaluations' AND column_name = 'prompt_kind') THEN
        ALTER TABLE cc_cbe_evaluations ADD COLUMN IF NOT EXISTS prompt_kind VARCHAR(24);
    END IF;
    -- the caller-stated X-CC-Agent value of a proxied request (bounded; Rust validates it when the run is attributed)
    ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS agent_header VARCHAR(64);
    -- A shell tool span's allow-listed command heads (cc_safety::command_head: executable plus subcommand, joined with
    -- " ; ", never an argument), so the Run Advisor can name the slow kind of command. NULL for other spans and older rows.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'command_head') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS command_head VARCHAR(255);
    END IF;
END $$;
"""

#: Indexes on the existing fact tables, built without blocking writes. Never run from schema.sql or at
#: start: only through apply_run_indexes (an explicit step). One statement each: CONCURRENTLY cannot
#: run inside a transaction block.
RUN_INDEX_STATEMENTS = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_telemetry_run ON cc_telemetry(run_id, timestamp)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_llm_usage_run ON cc_llm_usage(run_id, created_at)",
    # stuck alerts (stuck_alerts.collect): the open spans of a family, read every minute
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_spans_open_run ON cc_spans(run_id) WHERE end_time IS NULL",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_trace_steps_run ON cc_trace_steps(run_id, created_at)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cbe_eval_run ON cc_cbe_evaluations(run_id, timestamp)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_guardrail_run ON cc_guardrail_events(run_id, timestamp)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_prompt_usage_run ON cc_prompt_usage(run_id, last_used)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_ask_first_run ON cc_ask_first_events(run_id, created_at)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_spans_run ON cc_spans(run_id, start_time)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_llm_usage_span_time ON cc_llm_usage(span_id, created_at)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_spans_parent ON cc_spans(parent_span_id)"
    " WHERE parent_span_id IS NOT NULL",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_spans_conversation ON cc_spans(conversation_id)"
    " WHERE conversation_id <> ''",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_trace_steps_component ON cc_trace_steps(component, created_at)",
    # The Runs list window: roots (and their subagent runs) whose last request is after `since`, newest first.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_runs_ended ON cc_runs(ended_at DESC)",
    # idx_telemetry_span_time (span_id, timestamp DESC) serves every lookup idx_telemetry_span did.
    # Who did it (security plan S4): filtering the audit log by actor.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_audit_actor ON cc_audit_log (actor)",
    # The run Context tab: one request's telemetry pieces (RUN_CONTEXT_REQUEST_SQL).
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_telemetry_request ON cc_telemetry(request_id)"
    " WHERE request_id IS NOT NULL",
    # The Safety graphs' findings series (dashboard/guard_series.py): requests with a secret or personal data, by time. The
    # predicate is the query's own, so a 30-day read (60 days with the window before) skips the requests with no finding.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_telemetry_findings ON cc_telemetry(timestamp DESC)"
    " WHERE secrets_count > 0 OR pii_count > 0",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_telemetry_span",
)

_INDEX_NAME = re.compile(r"(?:EXISTS)\s+(\w+)")
_INVALID_INDEX_SQL = """SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relname = %s AND n.nspname = current_schema() AND NOT i.indisvalid"""


def missing_run_indexes(conn) -> list:
    """Names of the RUN_INDEX_STATEMENTS indexes the connected database does not have (valid) yet. Without them the per-run
    reads (usage, spans, trace steps of one run) scan whole tables: minutes at hundreds of thousands of rows."""
    wanted = [_INDEX_NAME.search(st).group(1) for st in RUN_INDEX_STATEMENTS if st.startswith("CREATE")]
    have = {r[0] for r in conn.execute(
        "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND i.indisvalid").fetchall()}
    return [n for n in wanted if n not in have]


def apply_run_indexes(dsn: str) -> dict:
    """Build RUN_INDEX_STATEMENTS on the database at `dsn`, one statement at a time in autocommit
    (lock_timeout 5 s). An INVALID index of the same name, left by an interrupted CONCURRENTLY build,
    is dropped first. Returns {index name: "ok" or the error's type name}; never exception text."""
    import psycopg

    names = [_INDEX_NAME.search(stmt).group(1) for stmt in RUN_INDEX_STATEMENTS]
    try:
        conn = psycopg.connect(dsn, autocommit=True)
    except Exception as e:
        return {name: type(e).__name__ for name in names}
    out: dict = {}
    try:
        conn.execute("SET lock_timeout = '5s'")
        for name, stmt in zip(names, RUN_INDEX_STATEMENTS):
            try:
                if conn.execute(_INVALID_INDEX_SQL, (name,)).fetchone():
                    conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                conn.execute(stmt)
                out[name] = "ok"
            except Exception as e:
                out[name] = type(e).__name__
    finally:
        conn.close()
    return out


#: Trace components of the runaway guard: their warned/blocked steps are not safety warnings.
GUARD_COMPONENTS = ("cache_check", "cache_guard", "runaway_guard", "rule_actions")
#: Trace components that observe rather than protect: their warned steps (e.g. a refused tool call) are no safety warning.
OBSERVE_COMPONENTS = ("tool_decisions", "run_tracker", "tool_calls", "debug_hold")


def request_cost(model: str, inp: int, out: int, cr: int, cw: int, cw1h: int, wire: Optional[str] = None) -> tuple:
    """(USD, unpriced) of one request (plan 2026-11-08 S6): an unknown model costs 0 and is unpriced, never the
    default price (the dashboard counts its tokens and flags it)."""
    from context_compiler.llm_usage import priced_cost
    c = priced_cost(model, inp, out, cr, cw, cw1h, wire=wire)
    return (0.0, True) if c is None else (c["cost"], False)


def run_delta(trace: Any, rows: list, now: Optional[float] = None) -> Optional[dict]:
    """One request's contribution to its cc_runs row (PostgresSink.emit_run adds it to the totals).
    None when the request has no run or was not counted (count_tokens). Runs on the trace writer thread."""
    import time
    from context_compiler.llm_usage import cost_of, is_miss
    ctx = getattr(trace, "run", None)
    if ctx is None or not getattr(ctx, "counted", True):
        return None
    u = getattr(trace, "usage_row", None) or {}

    def n(k: str) -> int:
        try:
            return max(int(u.get(k) or 0), 0)
        except (TypeError, ValueError):
            return 0
    inp, cr, cw, cw1h, out = (n("input_tokens"), n("cache_read_tokens"), n("cache_write_tokens"),
                              n("cache_write_1h_tokens"), n("output_tokens"))
    model = str(u.get("model") or "")[:100] if u else ""
    # priced as cc_llm_usage is (plan 2026-11-08): the routed upstream's wire, never a row the proxy marked unpriced
    cost = (0.0 if u.get("unpriced") else request_cost(model, inp, out, cr, cw, cw1h, wire=u.get("upstream_wire"))[0]) \
        if u else 0.0
    # cc_runs cost_usd / cache_misses / miss_cost_usd are a write-time cache (prices and a per-process estimate of the
    # miss rule as of this request). The dashboard never shows them: it recomputes every figure from cc_llm_usage
    # (context_compiler.spend, cc_rules::spend holds the one miss rule), and `cc-dashboard --reprice-runs` rewrites
    # this cache from the usage rows.
    cold = ctx.first_request or getattr(ctx, "first_for_model", False)
    miss = bool(u) and not cold and is_miss({"cache_read_tokens": cr, "cache_write_tokens": cw})
    actions = {r.get("action") for r in rows or () if isinstance(r, dict)}
    # The guard's own steps are not safety warnings (their counts live in cc_guard_events); its errors still count.
    safety = {r.get("action") for r in rows or ()
              if isinstance(r, dict) and r.get("component") not in GUARD_COMPONENTS + OBSERVE_COMPONENTS}
    policy = trace.policy if isinstance(getattr(trace, "policy", None), dict) else {}
    title = " ".join(redact_secrets(ctx.title).split())[:200] if ctx.title else ""
    from context_compiler import privacy_mode
    ident = getattr(trace, "identity", None)
    mode = privacy_mode.current_mode((ident.get("workspace") if isinstance(ident, dict) else None)
                                     or privacy_mode.WS_DEFAULT,
                                     client_floor=privacy_mode.client_floor_of(trace))  # writer thread: from the trace
    title = privacy_mode.protect_label(title, mode)  # Encrypted / Sealed: a length-and-hash view, never the text
    origin, origin_sender = run_origin(getattr(ctx, "prompt_kind", ""), getattr(ctx, "prompt_sender", ""),
                                       ctx.parent_run_id is not None, str(policy.get("client") or ""))
    reason = run_origin_reason(getattr(ctx, "prompt_kind", ""), getattr(ctx, "prompt_sender", ""),
                               ctx.parent_run_id is not None, str(policy.get("client") or ""))
    from context_compiler import privacy_stage
    # Pseudonymous works-council modes store the session's pseudonym (Standard: the id unchanged). The writer has no
    # connection: privacy_stage reads the process-level source the proxy registers.
    session_id = privacy_stage.session(None, (ident.get("workspace") if isinstance(ident, dict) else None)
                                       or privacy_mode.WS_DEFAULT, (ctx.session_id or "")[:64])
    from context_compiler.trace import compression_of
    # A request the guard blocked was never sent: no compression savings and no request (its turn still counts).
    guard_blocked = any(isinstance(r, dict) and r.get("component") in GUARD_COMPONENTS + ("content_moderation",)
                        and r.get("action") == "blocked" for r in rows or ())
    comp = {"tokens_saved": 0, "tokens_added": 0, "usd_saved": 0.0} if guard_blocked else compression_of(trace)
    sent = 0 if guard_blocked else 1
    return {
        "run_id": ctx.run_id, "parent_run_id": ctx.parent_run_id, "tool_use_id": (ctx.tool_use_id or "")[:64],
        "session_id": session_id, "client": str(policy.get("client") or "")[:32],
        "provider": str(policy.get("provider") or "")[:32], "title": title, "model": model,
        "started_at": float(getattr(trace, "started_at", None) or time.time()),
        "ended_at": float(now if now is not None else time.time()),
        "requests": sent, "turns": 1 if ctx.new_turn else 0, "retries": sent if getattr(ctx, "retry", False) else 0,
        "input_tokens": inp, "cache_read_tokens": cr, "cache_write_tokens": cw, "cache_write_1h_tokens": cw1h,
        "output_tokens": out, "cost_usd": cost, "cache_misses": 1 if miss else 0,
        "miss_cost_usd": cost if miss else 0.0,
        # a guard block marks the run blocked (G5); guard warnings stay in cc_guard_events
        "warned": int("warned" in safety), "blocked": int("blocked" in safety or guard_blocked), "errors": int("error" in actions),
        "compression_tokens_saved": comp["tokens_saved"], "compression_tokens_added": comp["tokens_added"],
        "compression_usd_saved": comp["usd_saved"],
        "agent_name": (getattr(ctx, "agent_name", "") or "")[:_AGENT_NAME_LEN],
        "agent_type": (getattr(ctx, "agent_type", "") or "")[:_AGENT_TYPE_LEN],
        "origin": origin, "origin_sender": redact_secrets(origin_sender)[:64],
        "origin_reason": reason or None,
        "path": "proxy",  # this function runs in the proxy's trace writer; embedded and gateway runs are tagged where they are written
        "privacy_mode": mode,
        # the caller-stated X-CC-Agent value, kept only for a run an application token made (Rust validates it later)
        "agent_header": (ident.get("agent_header") if isinstance(ident, dict) and ident.get("application") else None),
    }


def _parse_ts(value: Any):
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def handoff_notes(handoffs: list, agent_runs: dict, requests: list, labels: Optional[dict] = None,
                  window_s: float = 600.0) -> list:
    """Link handoff-report reads to the proxy requests that carried them.

    handoffs: report entries {writer, reader, file, write_time, read_time} (transcript agent ids);
    agent_runs: transcript agent id -> run_id; requests: {request_id, run_id, turn_seq, created_at (aware)}.
    Reader request: the first request of the reader's run at or after read_time (within window_s).
    Writer request: the writer's-run request closest to write_time (within window_s); two equally close
    requests give no note. Unmatched: no note."""
    import os
    from datetime import timedelta
    by_run: dict = {}
    for q in sorted((q for q in requests or () if isinstance(q, dict) and q.get("created_at")),
                    key=lambda q: q["created_at"]):
        by_run.setdefault(str(q.get("run_id")), []).append(q)
    window = timedelta(seconds=window_s)
    out = []
    for h in handoffs or ():
        if not isinstance(h, dict) or not isinstance(h.get("writer"), str) or not isinstance(h.get("reader"), str):
            continue
        w_run, r_run = agent_runs.get(h["writer"]), agent_runs.get(h["reader"])
        wt, rt = _parse_ts(h.get("write_time")), _parse_ts(h.get("read_time"))
        if not (w_run and r_run and wt and rt):
            continue
        reader = next((q for q in by_run.get(str(r_run), []) if rt <= q["created_at"] <= rt + window), None)
        cands = [q for q in by_run.get(str(w_run), []) if abs(q["created_at"] - wt) <= window]
        writer = None
        if cands:
            best = min(abs(q["created_at"] - wt) for q in cands)
            closest = [q for q in cands if abs(q["created_at"] - wt) == best]
            writer = closest[0] if len(closest) == 1 else None  # a tie: never guess
        if reader is None or writer is None:
            continue
        name = os.path.basename(str(h.get("file") or "").replace("\\", "/")) or str(h.get("file"))
        wl = (labels or {}).get(h.get("writer")) or h.get("writer")
        out.append((rt, {"reader_request_id": str(reader["request_id"]), "writer_request_id": str(writer["request_id"]),
                    "reader_run_id": str(r_run), "writer_run_id": str(w_run), "file": h.get("file"),
                    "writer": h.get("writer"), "reader": h.get("reader"), "writer_turn": writer.get("turn_seq"),
                    "text": f"read {name}, written by {wl} in turn {writer.get('turn_seq')}"}))
    out.sort(key=lambda p: p[0], reverse=True)  # newest read first (stable for equal times)
    return [n for _, n in out]
