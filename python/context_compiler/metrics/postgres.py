"""PostgreSQL metrics sink for production telemetry storage.

Requires: pip install agentqila[postgres]
  (installs psycopg[binary] and psycopg_pool)
"""
from __future__ import annotations
import atexit
import contextlib
import logging
import os
import queue
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.workspace_queue import WorkspaceQueue, current_workspace

logger = logging.getLogger("context_compiler.metrics.postgres")

try:
    import psycopg
    from psycopg_pool import ConnectionPool
    HAS_PSYCOPG = True
except ImportError:
    HAS_PSYCOPG = False

# Load SQL schema from file
_SCHEMA_PATH = Path(__file__).parent / "schema.sql"
if _SCHEMA_PATH.exists():
    SCHEMA_SQL = _SCHEMA_PATH.read_text(encoding="utf-8")
else:
    SCHEMA_SQL = ""
    logger.warning("schema.sql not found at %s", _SCHEMA_PATH)

#: Taken first by every schema-setup transaction (the proxy's sink, the dashboard's ensure steps): k replicas and
#: dashboards starting at once otherwise deadlock or collide in concurrent CREATE / ALTER (C3 R3 scale-out). Held
#: until that transaction ends; only setup waits on it.
SCHEMA_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('cc_schema_setup'))"

INSERT_TELEMETRY_SQL = """
INSERT INTO cc_telemetry (
    packet_id, agent_id, environment, timestamp,
    input_tokens, output_tokens, compression_ratio, quality_score, latency_ms,
    pii_count, pii_types, pii_redacted, secrets_count, blocked,
    source_type, source_name,
    guardrail_triggered, guardrail_action, guardrail_rule,
    span_id,
    completeness, redundancy_removed, structure_preserved,
    session_id, user_id, request_id, run_id, turn_seq
) VALUES (
    %(packet_id)s, %(agent_id)s, %(environment)s, to_timestamp(%(timestamp)s),
    %(input_tokens)s, %(output_tokens)s, %(compression_ratio)s, %(quality_score)s, %(latency_ms)s,
    %(pii_count)s, %(pii_types)s, %(pii_redacted)s, %(secrets_count)s, %(blocked)s,
    %(source_type)s, %(source_name)s,
    %(guardrail_triggered)s, %(guardrail_action)s, %(guardrail_rule)s,
    %(span_id)s,
    %(completeness)s, %(redundancy_removed)s, %(structure_preserved)s,
    %(session_id)s, %(user_id)s, %(request_id)s, %(run_id)s, %(turn_seq)s
)
"""

# One row per guardrail rule that fired on a piece (the interceptor's guardrail hook, content-free: detail stays NULL).
INSERT_GUARDRAIL_SQL = """
INSERT INTO cc_guardrail_events (
    packet_id, agent_id, timestamp,
    rule_name, action_taken, source_type, source_name, detail, run_id, turn_seq
) VALUES (
    %(packet_id)s, %(agent_id)s, to_timestamp(%(timestamp)s),
    %(rule_name)s, %(action_taken)s, %(source_type)s, %(source_name)s, %(detail)s, %(run_id)s, %(turn_seq)s
)
"""

def _protect_breakdown(breakdown):
    """A CBE breakdown made storable under the current privacy mode (privacy_mode.protect_tree). Fails closed: if the
    protection itself fails, an empty breakdown is stored (the scores are separate columns)."""
    try:
        from context_compiler import privacy_mode
        return privacy_mode.protect_tree(breakdown or {})
    except Exception as e:
        logger.warning("CBE breakdown protection failed (%s): breakdown not stored", type(e).__name__)
        return {}


INSERT_CBE_EVALUATION_SQL = """
INSERT INTO cc_cbe_evaluations (
    packet_id, span_id, agent_id, timestamp,
    overall_score, groundedness_score, hallucination_score, relevancy_score,
    policy_score, policy_violation_count, signal_count, latency_us, breakdown, run_id, turn_seq, prompt_kind
) VALUES (
    %(packet_id)s, %(span_id)s, %(agent_id)s, to_timestamp(%(timestamp)s),
    %(overall_score)s, %(groundedness_score)s, %(hallucination_score)s, %(relevancy_score)s,
    %(policy_score)s, %(policy_violation_count)s, %(signal_count)s, %(latency_us)s, %(breakdown)s,
    %(run_id)s, %(turn_seq)s, %(prompt_kind)s
)
"""

INSERT_CONTENT_SQL = """INSERT INTO cc_content (packet_id, source_type, source_name,
    original_text, compressed_text, original_tokens, compressed_tokens, protection, restorable)
VALUES (%(packet_id)s, %(source_type)s, %(source_name)s,
    %(original)s, %(compressed)s, %(original_tokens)s, %(compressed_tokens)s, %(protection)s, %(restorable)s)
ON CONFLICT (packet_id) DO NOTHING"""

INSERT_GUARD_EVENT_SQL = """INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, message, usd)
VALUES (%(run_id)s::uuid, %(root_run_id)s::uuid, %(request_id)s::uuid, %(kind)s, %(action)s, %(message)s, %(usd)s)"""
#: One predicted (or observed) prompt-cache miss: ids, cause and numbers, never content (cc_cache_misses).
INSERT_CACHE_MISS_SQL = """INSERT INTO cc_cache_misses (run_id, root_run_id, request_id, conversation_id, model, cause,
    action, prefix_tokens, est_usd, priced, ttl_1h)
VALUES (%(run_id)s::uuid, %(root_run_id)s::uuid, %(request_id)s::uuid, %(conversation_id)s, %(model)s, %(cause)s,
    %(action)s, %(prefix_tokens)s, %(est_usd)s, %(priced)s, %(ttl_1h)s)"""
#: One plan tool call's structure (counts and status codes, never text); the statement is plan_record's.
from context_compiler.plan_record import INSERT_NAMED_SQL as INSERT_PLAN_SNAPSHOT_SQL  # noqa: E402
#: Additive hourly rework aggregates per arm (cc_quality_signals); replicas add to the same row.
UPSERT_QUALITY_SIGNALS_SQL = """INSERT INTO cc_quality_signals (window_start, scope, workspace_id, run_id, feature, arm,
    requests, retries, calls, rework, refetch, results, errors, cuts, cost_units)
VALUES (to_timestamp(%(window_start)s), %(scope)s, %(workspace_id)s, %(run_id)s, %(feature)s, %(arm)s,
    %(requests)s, %(retries)s, %(calls)s, %(rework)s, %(refetch)s, %(results)s, %(errors)s, %(cuts)s, %(cost_units)s)
ON CONFLICT (window_start, scope, workspace_id, run_id, feature, arm) DO UPDATE SET
    requests = cc_quality_signals.requests + EXCLUDED.requests, retries = cc_quality_signals.retries + EXCLUDED.retries,
    calls = cc_quality_signals.calls + EXCLUDED.calls, rework = cc_quality_signals.rework + EXCLUDED.rework,
    refetch = cc_quality_signals.refetch + EXCLUDED.refetch, results = cc_quality_signals.results + EXCLUDED.results,
    errors = cc_quality_signals.errors + EXCLUDED.errors, cuts = cc_quality_signals.cuts + EXCLUDED.cuts,
    cost_units = cc_quality_signals.cost_units + EXCLUDED.cost_units"""
#: Additive hourly compression-shadow aggregates (cc_compression_shadow): what a technique WOULD have saved per content
#: sub-kind, counts only; replicas add to the same row.
_SHADOW_COUNTS = ("blocks", "blocks_saved", "bytes_in", "bytes_save", "tokens_in", "tokens_save", "rewrite_prefix_tokens",
                  "usd_save_micro", "recall_sum_milli", "recall_n", "recall_lt80") + tuple(f"recall_b{i}" for i in range(10))
UPSERT_COMPRESSION_SHADOW_SQL = ("INSERT INTO cc_compression_shadow (workspace_id, hour, sub_kind, technique, cache_state, "
    + ", ".join(_SHADOW_COUNTS) + ") VALUES (%(workspace_id)s, to_timestamp(%(hour)s), %(sub_kind)s, %(technique)s, "
    "%(cache_state)s, " + ", ".join(f"%({k})s" for k in _SHADOW_COUNTS) + ") "
    "ON CONFLICT (workspace_id, hour, sub_kind, technique, cache_state) DO UPDATE SET "
    + ", ".join(f"{k} = cc_compression_shadow.{k} + EXCLUDED.{k}" for k in _SHADOW_COUNTS))
#: A guard event's workspace by its request (shared mode; catalog_store's cc_guard_event_workspaces).
INSERT_GUARD_EVENT_WORKSPACE_SQL = """INSERT INTO cc_guard_event_workspaces (request_id, workspace_id)
VALUES (%(request_id)s::uuid, %(workspace_id)s) ON CONFLICT (request_id) DO NOTHING"""

#: One breakpoint hit or resolution (the interceptor's breakpoint path, content-free: ids, condition name, run).
INSERT_BREAKPOINT_EVENT_SQL = """INSERT INTO cc_breakpoint_events (breakpoint_id, span_id, packet_id, agent_id, trigger_type,
    trigger_detail, mode, action_taken, resolution, pause_duration_ms)
VALUES (%(breakpoint_id)s::uuid, %(span_id)s::uuid, %(packet_id)s::uuid, %(agent_id)s, %(trigger_type)s,
    %(trigger_detail)s::jsonb, %(mode)s, %(action_taken)s, %(resolution)s, %(pause_duration_ms)s)"""

# Span START — create row with no end_time (shows as "ongoing")
SPAN_START_SQL = """INSERT INTO cc_spans (span_id, agent_id, environment, start_time, call_count,
    total_input_tokens, total_output_tokens, tokens_saved, metadata,
    parent_span_id, conversation_id, kind, name, run_id, turn_seq, command_head)
VALUES (%(span_id)s, %(agent_id)s, %(environment)s,
        to_timestamp(%(start_time)s), 0, 0, 0, 0,
        COALESCE(%(metadata)s::jsonb, '{}'),
        %(parent_span_id)s, %(conversation_id)s, %(kind)s, %(name)s, %(run_id)s, %(turn_seq)s, %(command_head)s)
ON CONFLICT (span_id) DO NOTHING
"""


def span_start_sql(head: bool = True) -> str:
    """The span-start insert; head=False leaves command_head out (a cc_spans not yet migrated)."""
    if head:
        return SPAN_START_SQL
    return SPAN_START_SQL.replace(", turn_seq, command_head)", ", turn_seq)").replace(
        ", %(turn_seq)s, %(command_head)s)", ", %(turn_seq)s)")

# Span END — update with aggregated stats from telemetry. is_error (a tool span's tool_result flag) sets
# task_completed / error_patterns and marks metadata.error_tracked (so "0 errors" differs from "not
# recorded"); NULL (unknown) keeps what the span already has.
SPAN_END_SQL = """INSERT INTO cc_spans (span_id, agent_id, environment, start_time, end_time, call_count,
    avg_quality, total_input_tokens, total_output_tokens, tokens_saved,
    session_id, user_id, task_completed, error_patterns, metadata)
SELECT
    %(span_id)s, %(agent_id)s, %(environment)s,
    to_timestamp(%(start_time)s),
    to_timestamp(%(start_time)s) + INTERVAL '1 millisecond' * %(duration_ms)s,
    COUNT(*),
    AVG(quality_score),
    COALESCE(SUM(input_tokens), 0),
    COALESCE(SUM(output_tokens), 0),
    COALESCE(SUM(input_tokens - output_tokens), 0),
    COALESCE(MAX(session_id), ''),
    COALESCE(MAX(user_id), ''),
    NOT %(is_error)s::boolean,
    CASE WHEN %(is_error)s::boolean THEN ARRAY['tool returned an error']::text[] END,
    CASE WHEN %(is_error)s::boolean IS NOT NULL THEN '{"error_tracked": true}'::jsonb ELSE '{}'::jsonb END
FROM cc_telemetry
WHERE span_id = %(span_id)s::uuid
ON CONFLICT (span_id) DO UPDATE SET
    end_time = EXCLUDED.end_time,
    call_count = EXCLUDED.call_count,
    avg_quality = EXCLUDED.avg_quality,
    total_input_tokens = EXCLUDED.total_input_tokens,
    total_output_tokens = EXCLUDED.total_output_tokens,
    tokens_saved = EXCLUDED.tokens_saved,
    session_id = EXCLUDED.session_id,
    user_id = EXCLUDED.user_id,
    task_completed = COALESCE(EXCLUDED.task_completed, cc_spans.task_completed),
    error_patterns = COALESCE(EXCLUDED.error_patterns, cc_spans.error_patterns),
    metadata = CASE WHEN %(is_error)s::boolean IS NOT NULL
                    THEN COALESCE(cc_spans.metadata, '{}'::jsonb) || '{"error_tracked": true}'::jsonb
                    ELSE cc_spans.metadata END
"""

# One request's contribution to its run (see runs.run_delta): totals = totals + delta.
# (column, value placeholder, ON CONFLICT assignment); text keys keep their first non-empty value.
def _first(col: str) -> str:
    return f"{col} = CASE WHEN r.{col} = '' THEN EXCLUDED.{col} ELSE r.{col} END"


def _add(col: str) -> str:
    return f"{col} = r.{col} + EXCLUDED.{col}"


_RUN_UPSERT_COLS = (
    ("run_id", "%(run_id)s::uuid", None),
    ("parent_run_id", "%(parent_run_id)s::uuid", "parent_run_id = COALESCE(r.parent_run_id, EXCLUDED.parent_run_id)"),
    ("tool_use_id", "%(tool_use_id)s", _first("tool_use_id")),
    ("session_id", "%(session_id)s", _first("session_id")),
    ("client", "%(client)s", _first("client")),
    ("provider", "%(provider)s", _first("provider")),
    ("title", "%(title)s", _first("title")),
    ("model", "%(model)s::text",
     """model = CASE WHEN EXCLUDED.model <> ''
                  AND COALESCE((r.models->>EXCLUDED.model)::int, 0) + 1 > COALESCE((r.models->>r.model)::int, 0)
                 THEN EXCLUDED.model ELSE r.model END"""),
    ("models", "CASE WHEN %(model)s::text = '' THEN '{}'::jsonb ELSE jsonb_build_object(%(model)s::text, 1) END",
     """models = CASE WHEN EXCLUDED.model = '' THEN r.models
                  ELSE jsonb_set(r.models, ARRAY[EXCLUDED.model],
                                 to_jsonb(COALESCE((r.models->>EXCLUDED.model)::int, 0) + 1)) END"""),
    ("started_at", "to_timestamp(%(started_at)s)", "started_at = LEAST(r.started_at, EXCLUDED.started_at)"),
    ("ended_at", "to_timestamp(%(ended_at)s)", "ended_at = GREATEST(r.ended_at, EXCLUDED.ended_at)"),
    *((c, f"%({c})s", _add(c)) for c in (
        "requests", "turns", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
        "output_tokens", "cost_usd", "cache_misses", "miss_cost_usd", "warned", "blocked", "errors",
        "compression_tokens_saved", "compression_tokens_added", "compression_usd_saved", "retries")),
    ("agent_name", "%(agent_name)s", _first("agent_name")),
    ("agent_type", "%(agent_type)s", _first("agent_type")),
    # origin: the first decisive value wins ('unknown' is the undecided default)
    ("origin", "%(origin)s", "origin = CASE WHEN r.origin = 'unknown' THEN EXCLUDED.origin ELSE r.origin END"),
    ("origin_sender", "%(origin_sender)s",
     "origin_sender = CASE WHEN r.origin_sender = '' THEN EXCLUDED.origin_sender ELSE r.origin_sender END"),
    # origin_reason: only while the origin is undecided; a decided origin carries none
    ("origin_reason", "%(origin_reason)s",
     """origin_reason = CASE WHEN r.origin = 'unknown' THEN EXCLUDED.origin_reason ELSE r.origin_reason END"""),
    # path: no path yet takes the new one, the same path stays, two different paths make the run 'hybrid'
    # (cc_runs::path::merge is the Rust rule; a Postgres test checks the two agree)
    ("path", "%(path)s",
     """path = CASE WHEN r.path IS NULL THEN EXCLUDED.path
                   WHEN EXCLUDED.path IS NULL OR EXCLUDED.path = r.path THEN r.path
                   ELSE 'hybrid' END"""),
    # agent_header: the caller-stated X-CC-Agent value of a proxied request (the first one stays)
    ("agent_header", "%(agent_header)s", "agent_header = COALESCE(r.agent_header, EXCLUDED.agent_header)"),
    # privacy_mode: the strictest mode any request of the run ran under (standard < encrypted < sealed)
    ("privacy_mode", "%(privacy_mode)s",
     """privacy_mode = CASE WHEN array_position(ARRAY['standard','encrypted','sealed'], EXCLUDED.privacy_mode)
                              > array_position(ARRAY['standard','encrypted','sealed'], r.privacy_mode)
                         THEN EXCLUDED.privacy_mode ELSE r.privacy_mode END"""),
)
#: cc_runs columns added by guarded ALTERs (runs.RUN_TABLES_SQL): a database where that ALTER has not run yet
#: (it could not take the table lock) gets an upsert without them, so run deltas are still written.
#: cc_llm_usage measured output timing columns (time analytics; written only when present and measured)
USAGE_TIMING_COLUMNS = ("thinking_ms", "answer_ms", "tool_request_ms", "output_timing_basis")
USAGE_COMPLETION_COLUMNS = ("completion", "termination", "usage_basis")
USAGE_IDEM_COLUMN = "idem_key"  # proxy hardening Task 11 (D8)
USAGE_IDEM_INDEX = "ux_cc_llm_usage_idem_key"
#: The columns every usage insert needs (a replayed record without one is malformed).
USAGE_REQUIRED_KEYS = frozenset(("model", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"))
#: The keys a usage row may carry into the outbox (the columns emit_llm_usage writes): nothing else is stored there.
USAGE_PAYLOAD_KEYS = frozenset((
    "agent_id", "span_id", "model", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
    "output_tokens", "request_bytes_original", "request_bytes_sent", "request_id", "run_id", "turn_seq",
    "thinking_tokens", "text_tokens", "tool_tokens", "output_split_basis", "harness", "latency_ms", "estimated",
    "thinking_ms", "answer_ms", "tool_request_ms", "output_timing_basis", "completion", "termination", "usage_basis",
    "idem_key", "upstream_id", "unpriced", "proxy_overhead_ms"))


_PLACEHOLDER = __import__("re").compile(r"%\((\w+)\)s")
_PLAIN_VALUE = (str, int, float, bool, type(None))


def _columns_of(sql: str) -> frozenset:
    """The named parameters an insert takes: the exact key set a replayed decision row must carry."""
    return frozenset(_PLACEHOLDER.findall(sql))


def _minimal_decision_row(kind: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """What a decision row may hold ON DISK in the outbox (hardening review, 2026-11-08): content-minimal. A guard
    message is clipped to 200 characters through the secret scrubber, a guardrail's detail is dropped (NULL), a
    breakpoint's trigger detail keeps only numeric / boolean values. Ids, kinds, actions and numbers are kept."""
    row = dict(row)
    if kind == _GUARD:
        from context_compiler.secret_redact import redact_secrets
        row["message"] = redact_secrets(str(row.get("message") or ""))[:200]
    elif kind == _GUARDRAIL:
        row["detail"] = None
    elif kind == _BREAKPOINT:
        import json as _json
        try:
            d = _json.loads(row.get("trigger_detail") or "{}")
        except ValueError:
            d = {}
        d = {k: v for k, v in (d.items() if isinstance(d, dict) else ())
             if isinstance(v, (bool, int, float)) and not isinstance(v, str)}
        row["trigger_detail"] = _json.dumps(d)
    return row


def _is_data_error(e) -> bool:
    """The row itself was refused (a data or constraint error): the only errors an outbox record is quarantined for.
    A schema problem (ProgrammingError, UndefinedColumn) or a connection error is never the row's fault."""
    names = {c.__name__ for c in type(e).__mro__}
    return bool(names & {"IntegrityError", "DataError"})


def _is_connection_error(e) -> bool:
    """The database could not be reached (retried from the outbox), as opposed to a refused row."""
    names = {c.__name__ for c in type(e).__mro__}
    return bool(names & {"OperationalError", "PoolTimeout", "PoolClosed", "InterfaceError"}) or isinstance(e, OSError)
RUN_OPTIONAL_COLUMNS = ("compression_tokens_saved", "compression_tokens_added", "compression_usd_saved", "retries",
                        "agent_name", "agent_type", "origin", "origin_sender", "origin_reason", "path", "privacy_mode", "agent_header")


def upsert_run_sql(missing: Any = ()) -> str:
    """The cc_runs upsert, leaving out the optional columns in `missing`."""
    cols = [c for c in _RUN_UPSERT_COLS if c[0] not in set(missing or ())]
    names = ", ".join(c[0] for c in cols)
    values = ", ".join(c[1] for c in cols)
    sets = ",\n    ".join(c[2] for c in cols if c[2])
    return f"INSERT INTO cc_runs AS r ({names})\nVALUES ({values})\nON CONFLICT (run_id) DO UPDATE SET\n    {sets}\n"


UPSERT_RUN_SQL = upsert_run_sql()

# cc_runs VARCHAR widths: an over-long value would fail the row and lose the whole delta.
_RUN_TEXT_WIDTHS = (("tool_use_id", 64), ("session_id", 64), ("client", 32), ("provider", 32),
                    ("title", 200), ("model", 100), ("agent_name", 200), ("agent_type", 64),
                    ("origin", 24), ("origin_sender", 64), ("origin_reason", 16), ("path", 12), ("privacy_mode", 12),
                    ("agent_header", 64))
# emit_run fills what a delta leaves out (or sets to None): text "" and counters 0.
_RUN_DEFAULTS: Dict[str, Any] = {
    **{k: "" for k in ("tool_use_id", "session_id", "client", "provider", "title", "model", "agent_name",
                       "agent_type", "origin_sender")},
    "origin": "unknown", "origin_reason": None, "path": None, "privacy_mode": "standard", "agent_header": None,
    **{k: 0 for k in ("requests", "turns", "input_tokens", "cache_read_tokens", "cache_write_tokens",
                      "cache_write_1h_tokens", "output_tokens", "cache_misses", "warned", "blocked", "errors",
                      "compression_tokens_saved", "compression_tokens_added", "retries")},
    "cost_usd": 0.0, "miss_cost_usd": 0.0, "compression_usd_saved": 0.0,
}

# Row kinds the background writer handles, in the order one batch writes them.
# Span starts go first and span ends after the telemetry they aggregate; run deltas then guard events go last.
_SPAN_START, _TELEMETRY, _CONTENT, _SPAN_END, _RUN, _GUARD, _GUARD_WS, _GUARDRAIL, _BREAKPOINT, _CACHE_MISS, _QUALITY, _SHADOW, _PLAN = (
    "span_start", "telemetry", "content", "span_end", "run", "guard_event", "guard_event_workspace",
    "guardrail_event", "breakpoint_event", "cache_miss", "quality_signals", "compression_shadow",
    "plan_snapshot")
#: hardening D7 (Task 12b): the decision tables a database outage must not lose (guard warnings and blocks and their
#: workspace link, guardrail firings, breakpoint events). They go to the outbox as `audit` records and are replayed with
#: the same SQL; every other batch row stays optional (dropped and counted).
MANDATORY_BATCH_KINDS = (_GUARD, _GUARD_WS, _GUARDRAIL, _BREAKPOINT)

_WRITE_ORDER = (
    (_SPAN_START, SPAN_START_SQL),
    (_TELEMETRY, INSERT_TELEMETRY_SQL),
    (_CONTENT, INSERT_CONTENT_SQL),
    (_SPAN_END, SPAN_END_SQL),
    (_RUN, UPSERT_RUN_SQL),
    (_GUARD, INSERT_GUARD_EVENT_SQL),
    (_GUARD_WS, INSERT_GUARD_EVENT_WORKSPACE_SQL),
    (_GUARDRAIL, INSERT_GUARDRAIL_SQL),
    (_BREAKPOINT, INSERT_BREAKPOINT_EVENT_SQL),
    (_CACHE_MISS, INSERT_CACHE_MISS_SQL),
    (_QUALITY, UPSERT_QUALITY_SIGNALS_SQL),
    (_SHADOW, UPSERT_COMPRESSION_SHADOW_SQL),
    (_PLAN, INSERT_PLAN_SNAPSHOT_SQL),  # optional: counts only, dropped and counted on an outage like cache misses
)

#: (table, time column) deleted by purge_old_rows; cc_runs is handled by PURGE_RUNS_SQL.
RETENTION_TABLES = (
    ("cc_content", "created_at"), ("cc_telemetry", "created_at"), ("cc_spans", "start_time"),
    ("cc_guardrail_events", "timestamp"), ("cc_ab_tests", "timestamp"), ("cc_cbe_evaluations", "timestamp"),
    ("cc_quality_alerts", "timestamp"), ("cc_pii_vault", "created_at"), ("cc_llm_usage", "created_at"),
    ("cc_trace_steps", "created_at"), ("cc_cache_misses", "created_at"), ("cc_plan_snapshots", "created_at"), ("cc_stuck_alerts", "raised_at"), ("cc_quality_signals", "window_start"), ("cc_compression_shadow", "hour"), ("cc_page_views", "day"), ("cc_prompt_usage", "last_used"), ("cc_ask_first_events", "created_at"), ("cc_readiness", "created_at"),
    ("cc_context_manifest", "created_at"), ("cc_debug_holds", "ts"),
    ("cc_flight_events", "observed_at"),
    ("cc_finding_audit", "at"), ("cc_finding_state", "updated_at"), ("cc_action_state", "updated_at"), ("cc_action_previews", "created_at"), ("cc_action_meta", "updated_at"),
    ("cc_interventions", "at"), ("cc_run_events", "received_at"),
    ("cc_attachment_events", "created_at"), ("cc_tool_access_decisions", "created_at"),
    ("cc_tool_access_minutes", "minute"), ("cc_budget_ledger", "updated_at"), ("cc_budget_events", "minute"),
    ("cc_guard_event_workspaces", "created_at"), ("cc_request_gateways", "created_at"), ("cc_gateway_costs", "at"),
    ("cc_gateway_reconciliations", "created_at"), ("cc_runtime_hosts", "last_seen"),
    ("cc_budget_leases", "granted_at"), ("cc_runtime_charges", "created_at"), ("cc_runtime_batches", "received_at"), ("cc_otlp_spans_seen", "first_seen"), ("cc_managed_checks", "minute"),
    ("cc_tool_decisions", "created_at"), ("cc_guard_events", "created_at"), ("cc_rule_firings", "created_at"),
    # anomaly detector: events and links first, the incident row last (a purged incident leaves no orphans for long)
    ("cc_incident_events", "at"), ("cc_incident_links", "created_at"), ("cc_anomalies", "created_at"), ("cc_incidents", "last_seen"),
    # hourly trace rollup: dropped with the raw rows it was made of (cc_trace_rollup_state is two timestamps, kept)
    *((t, "hour") for t in ("cc_trace_rollup_requests", "cc_trace_rollup_stage", "cc_trace_rollup_action",
                            "cc_trace_rollup_decision", "cc_trace_rollup_substage", "cc_trace_rollup_saved",
                            "cc_trace_rollup_forward", "cc_trace_rollup_forward_hour", "cc_trace_rollup_timing",
                            "cc_trace_rollup_facts")),
)
#: Tables kept at least this many days whatever the retention setting: the budget ledger (R2 slice 4 spec 4.1).
#: C3 R3 embedded SDK: leases and charges (the dedup keys of (workspace, request_id)) cover the period and the one
#: before it.
RETENTION_MIN_DAYS = {"cc_finding_state": 180, "cc_action_state": 180, "cc_action_previews": 180, "cc_action_meta": 180, "cc_budget_ledger": 400, "cc_budget_leases": 62, "cc_runtime_charges": 62}
#: Tables kept exactly this many days whatever the retention setting (C3 R3 gateways): per-request gateway records,
#: gateway-reported costs and reconciliation runs.
#: C3 R3 embedded SDK: upload idempotency keys, 7 days.
RETENTION_FIXED_DAYS = {"cc_page_views": 90, "cc_request_gateways": 90, "cc_gateway_costs": 90, "cc_gateway_reconciliations": 90,
                        "cc_runtime_batches": 7, "cc_otlp_spans_seen": 30}
#: Rows one purge statement deletes; each batch is its own short transaction.
PURGE_BATCH = 5000
# Runs older than the window, unless one of their subagent runs is newer. One level only: an old
# run whose only recent descendant is a grandchild (subagent of a subagent) is deleted; its old child
# survives (it has a recent child) with a parent_run_id that no longer resolves.
PURGE_RUNS_SQL = """DELETE FROM cc_runs WHERE ctid IN (
    SELECT r.ctid FROM cc_runs r WHERE r.ended_at < NOW() - make_interval(days => %(days)s)
      AND NOT EXISTS (SELECT 1 FROM cc_runs c WHERE c.parent_run_id = r.run_id
                      AND c.ended_at >= NOW() - make_interval(days => %(days)s))
    LIMIT %(batch)s)"""


def purge_old_rows(conn: Any, retention_days: int, max_batches: Optional[int] = None) -> Dict[str, int]:
    """Delete rows older than `retention_days` (>= 1, else ValueError) from every retained table, in
    batches of PURGE_BATCH rows, each batch its own transaction (no long lock, no huge WAL burst).
    `max_batches` (default none) bounds the batches per table in one call; the rest goes at the next call.
    A failure costs only that table's remaining rows: {table: rows deleted, or -1}."""
    days = int(retention_days)
    if days < 1:
        raise ValueError("retention_days must be at least 1")
    conn.commit()  # end any implicit transaction, so each batch below commits on its own
    out: Dict[str, int] = {}
    for table, col in (*RETENTION_TABLES, ("cc_runs", None)):
        sql = PURGE_RUNS_SQL if col is None else (
            f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table}"
            f" WHERE {col} < NOW() - make_interval(days => %(days)s) LIMIT %(batch)s)")
        keep = RETENTION_FIXED_DAYS.get(table) or max(days, RETENTION_MIN_DAYS.get(table, 0))
        total = 0
        batches = 0
        try:
            while True:
                with conn.transaction():
                    n = conn.execute(sql, {"days": keep, "batch": PURGE_BATCH}).rowcount
                total += max(n, 0)
                batches += 1
                if n < PURGE_BATCH or (max_batches is not None and batches >= max_batches):
                    break
            out[table] = total
        except Exception:
            out[table] = -1
    conn.commit()
    return out


def _strip_nul(row: dict) -> dict:
    """Copy of `row` without NUL characters in its string (and list-of-string) values."""
    out = None
    for k, v in row.items():
        if isinstance(v, str):
            if "\x00" in v:
                out = out if out is not None else dict(row)
                out[k] = v.replace("\x00", "")
        elif isinstance(v, list) and any(isinstance(x, str) and "\x00" in x for x in v):
            out = out if out is not None else dict(row)
            out[k] = [x.replace("\x00", "") if isinstance(x, str) else x for x in v]
    return row if out is None else out


# Errors caused by a row's data rather than by the connection: worth retrying row by row.
if HAS_PSYCOPG:
    _ROW_ERRORS: tuple = (psycopg.DataError, psycopg.IntegrityError, psycopg.ProgrammingError)
else:
    _ROW_ERRORS = ()


def _flush_at_exit(ref: "weakref.ref") -> None:
    sink = ref()
    if sink is not None:
        sink.flush(timeout=5.0)


#: Seconds a handoff call waits for a pooled connection. A down database then fails an import's audit write in
#: about this long (the import warns and keeps its decision in memory) instead of stalling for the pool default (30 s).
HANDOFF_POOL_TIMEOUT_S = 2.0


def _need(record: Any, key: str) -> Any:
    """record[key], or a ValueError naming the missing key (a malformed record, not a bare KeyError)."""
    try:
        return record[key]
    except (KeyError, TypeError):
        raise ValueError(f"handoff record is missing required key {key!r}") from None


class PostgresSink:
    """Write telemetry packets to PostgreSQL.

    Usage::

        sink = PostgresSink("postgresql://user:pass@localhost:5432/cc_metrics")
        sink.emit(packet)
        sink.close()

    Or as a context manager::

        with PostgresSink(dsn) as sink:
            sink.emit(packet)

    `emit`, `emit_content`, `emit_span` and `emit_run` never touch the database on the caller's
    thread: they put the row on a bounded queue and return. One background writer
    thread takes up to `batch_size` rows (or whatever arrived within `flush_interval`
    seconds) and writes each table's rows with one `executemany`, all in one
    transaction. The queue is split per workspace (C3 R3 SO24, `workspace_queue.WorkspaceQueue`): each workspace
    holds at most max_queue ÷ 8 rows (at least 256) and drops its own oldest row when full, drained round-robin, so
    one workspace's burst never drops another's rows (`dropped_by_workspace`). Workspace "" (local mode,
    unattributed) is today's queue: a full queue drops the new row. A failed batch is logged (exception type
    only, never the message, which can carry the DSN) and dropped. `queued`,
    `written`, `dropped` and `failed` count rows. Code that reads back what it just
    wrote must call `flush()` first. The other writes (`emit_llm_usage`,
    `emit_trace_steps`, guardrail, CBE, vault) stay synchronous; their callers
    already run them off the request path.
    """

    def __init__(self, dsn: str, pool_size: int = 5, *, pool: Any = None, batch_size: int = 500,
                 flush_interval: float = 0.5, max_queue: int = 50_000):
        if pool is not None:
            # Caller-supplied pool (tests, benchmarks): the schema is assumed to exist.
            self._pool = pool
        else:
            if not HAS_PSYCOPG:
                raise ImportError(
                    "PostgreSQL sink requires psycopg. "
                    "Install with: pip install agentqila[postgres]"
                )
            # reconnect_timeout 5 s: the pool's reconnect backoff doubles within one attempt cycle (1, 2, 4, 8 ... s up to
            # the timeout, 5 minutes by default), so a replica would refuse token lookups for many seconds after the
            # database returns; a cycle that gives up starts a new one at 1 s (scale-out recovery within ~5 s).
            self._dsn = dsn  # hardening Task 11: the outbox replay connects directly (never behind the pool's backoff)
            check = getattr(ConnectionPool, "check_connection", None)  # stale connections replaced on checkout (3.2+)
            self._pool = ConnectionPool(dsn, min_size=1, max_size=pool_size, reconnect_timeout=5.0,
                                        **({"check": check} if check else {}))
            self._ensure_schema()
            self._ensure_idem_index()
            self._detect_run_columns()
            self._detect_usage_timing()
        self._start_writer(batch_size, flush_interval, max_queue)

    #: (kind, SQL) per table in write order; the cc_runs upsert leaves out optional columns the database lacks.
    _write_order = _WRITE_ORDER

    def _detect_run_columns(self) -> bool:
        """Build the cc_runs upsert from the optional columns that exist (information_schema, current schema), and
        the span-start insert without command_head when cc_spans lacks it. Best effort: on failure the full
        statements stay. Returns True when the write order changed."""
        try:
            with self._pool.connection() as conn:
                cols = conn.execute(
                    """SELECT table_name, column_name FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name IN ('cc_runs', 'cc_spans')""").fetchall()
                conn.rollback()
            have = {c for t, c in cols if t == "cc_runs"}
            spans = {c for t, c in cols if t == "cc_spans"}
        except Exception as e:
            logger.warning("could not read cc_runs columns: %s", type(e).__name__)
            return False
        missing = [c for c in RUN_OPTIONAL_COLUMNS if have and c not in have]
        if missing:
            logger.warning("cc_runs lacks %s: run deltas are written without them", ", ".join(missing))
        head = not spans or "command_head" in spans
        if not head:
            logger.warning("cc_spans lacks command_head: span starts are written without it")
        order = tuple((k, upsert_run_sql(missing) if k == _RUN else span_start_sql(head) if k == _SPAN_START else sql)
                      for k, sql in _WRITE_ORDER)
        changed = order != self._write_order
        self._write_order = order
        return changed

    #: cc_llm_usage has the four measured-timing columns (schema.sql ALTERs); False: usage rows are written without them
    _usage_timing = True
    _usage_completion = True
    _usage_upstream = False
    _usage_overhead = False  # cc_llm_usage.proxy_overhead_ms exists (detected once at start; absent: rows are written without it)
    _usage_idem = False
    outbox = None  # proxy hardening Task 11: set by the proxy (context_compiler.outbox.Outbox)
    outbox_appended_failed = 0

    def _detect_usage_timing(self) -> None:
        """Once at start, failing closed: the timing columns are written only when the lookup ran and found all of
        them; a failed lookup or an empty answer means 'absent', so usage is still recorded (without the timing)."""
        try:
            with self._pool.connection() as conn:
                have = {r[0] for r in conn.execute(
                    """SELECT column_name FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name = 'cc_llm_usage'""").fetchall()}
                conn.rollback()
        except Exception as e:
            logger.warning("could not read cc_llm_usage columns: %s", type(e).__name__)
            self._usage_timing = False
            self._usage_completion = False
            self._usage_idem = False
            return
        self._usage_completion = set(USAGE_COMPLETION_COLUMNS) <= have
        self._usage_upstream = {"upstream_id", "unpriced"} <= have
        self._usage_overhead = "proxy_overhead_ms" in have
        self._idem_column = USAGE_IDEM_COLUMN in have
        self._usage_idem = self._idem_column and self._idem_index_exists()
        if not set(USAGE_TIMING_COLUMNS) <= have:
            self._usage_timing = False
            logger.warning("cc_llm_usage lacks the output timing columns: usage is written without them")

    # ── Background writer ──────────────────────────────────────────────────

    def _start_writer(self, batch_size: int, flush_interval: float, max_queue: int) -> None:
        self._batch_size = max(1, int(batch_size))
        self._flush_interval = max(0.0, float(flush_interval))
        self._q = WorkspaceQueue(max(1, int(max_queue)), local_drop="new")
        self._count_lock = threading.Lock()
        self.queued = 0     # rows accepted onto the queue
        self.written = 0    # rows written (committed)
        self.dropped = 0    # rows refused: queue full, or emitted after close()
        self.failed = 0     # rows lost to a failed batch
        self._flushing = 0  # flush() callers waiting: the writer stops waiting for more rows
        self._closed = False
        self._writer = threading.Thread(target=self._run_writer, name="cc-postgres-writer", daemon=True)
        self._writer.start()
        atexit.register(_flush_at_exit, weakref.ref(self))

    def _enqueue(self, kind: str, row: Any, workspace: Optional[str] = None) -> None:
        """Never blocks, never raises. `workspace`: the row's workspace (default: the one this thread serves)."""
        try:
            if self._closed:
                raise queue.Full
            accepted, evicted = self._q.put(current_workspace() if workspace is None else workspace, (kind, row))
            with self._count_lock:
                self.queued += int(accepted)
                self.dropped += int(not accepted) + evicted
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def dropped_by_workspace(self) -> Dict[str, int]:
        """Rows the queue dropped per workspace ("" = local mode / unattributed), since start (SO24)."""
        return self._q.dropped_by_workspace()

    def _run_writer(self) -> None:
        while True:
            try:
                first = self._q.get(timeout=0.5)
            except queue.Empty:
                if self._closed:
                    return
                continue
            batch = [first]
            deadline = time.monotonic() + self._flush_interval
            while len(batch) < self._batch_size:
                try:
                    batch.append(self._q.get_nowait())
                    continue
                except queue.Empty:
                    pass
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._flushing or self._closed:
                    break
                try:
                    batch.append(self._q.get(timeout=min(remaining, 0.05)))
                except queue.Empty:
                    pass
            try:
                self._write_batch(batch)
            finally:
                for _ in batch:
                    self._q.task_done()

    def _write_batch(self, batch: list, _retried: bool = False) -> None:
        """Write one batch in one transaction: one executemany per table, in _WRITE_ORDER.

        If the batch fails on its data (a bad row: DataError / IntegrityError /
        ProgrammingError), each row is retried in its own transaction so one bad
        row costs only itself. A connection-level failure (OperationalError,
        PoolTimeout, ...) drops the whole batch: retrying row by row would only
        wait on the same broken connection once per row."""
        try:
            groups = self._prepare(batch)
        except Exception as e:
            self.failed += len(batch)
            logger.warning("Telemetry batch of %d row(s) not written (non-fatal): %s",
                           len(batch), type(e).__name__)
            return
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    for kind, sql in self._write_order:
                        if groups[kind]:
                            cur.executemany(sql, groups[kind])
                conn.commit()
            self.written += len(batch)
            return
        except Exception as e:
            # A cc_runs column the upsert expects is gone (or never added): rebuild it once and retry.
            if (HAS_PSYCOPG and isinstance(e, psycopg.errors.UndefinedColumn) and not _retried
                    and self._detect_run_columns()):
                return self._write_batch(batch, _retried=True)
            if not isinstance(e, _ROW_ERRORS):
                try:
                    kept = self._keep_mandatory(groups) if _is_connection_error(e) else 0
                except Exception:  # never kill the writer thread
                    kept = 0
                self.failed += len(batch) - kept
                logger.warning("Telemetry batch of %d row(s) not written (non-fatal): %s%s",
                               len(batch), type(e).__name__,
                               f"; {kept} decision row(s) kept in the outbox" if kept else "")
                return
            logger.warning("Telemetry batch of %d row(s) failed (%s); retrying row by row",
                           len(batch), type(e).__name__)
        bad, last_error = 0, ""
        for kind, sql in self._write_order:
            for row in groups[kind]:
                try:
                    with self._pool.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(sql, [row])
                        conn.commit()
                    self.written += 1
                except Exception as e:
                    bad += 1
                    last_error = type(e).__name__
        if bad:
            self.failed += bad
            logger.warning("Telemetry: %d of %d row(s) not written (non-fatal): %s",
                           bad, len(batch), last_error)

    def _keep_mandatory(self, groups: Dict[str, list]) -> int:
        """hardening D7: put the batch's decision rows in the outbox (prepared, so already redacted); returns how many
        were kept. Without an outbox: none (the batch is dropped as before)."""
        if self.outbox is None:
            return 0
        from context_compiler.outbox import Outbox as _Outbox
        kept = 0
        for kind in MANDATORY_BATCH_KINDS:
            for row in groups.get(kind) or ():
                try:  # never raises: the batch writer must survive a disk or encoding problem here
                    key = _Outbox.new_key("audit", row.get("request_id") if isinstance(row, dict) else None)
                    if self.outbox.append("audit", key, {"t": kind, "row": _minimal_decision_row(kind, row)}):
                        kept += 1
                except Exception as e:
                    logger.warning("decision row not kept in the outbox: %s", type(e).__name__)
        return kept

    @staticmethod
    def _prepare(batch: list) -> Dict[str, list]:
        """Group a batch per table (FIFO within each; cc_runs rows ordered by run_id), strip NUL characters (PostgreSQL text
        cannot hold them; one would fail the whole batch), then redact content. NULs go
        first: a secret split by NULs would slip past redaction and be joined by the strip.

        A content row that arrives with `protection` set is trusted to be the interceptor gate's output
        (content_protect.protect_pair); it only gets the secret_redact second pass. A row with protection None is
        protected here, one-way."""
        groups: Dict[str, list] = {kind: [] for kind, _ in _WRITE_ORDER}
        for kind, row in batch:
            row = _strip_nul(row)
            if kind == _CONTENT:
                from context_compiler.secret_redact import redact_secrets
                if row.get("protection") is None:  # did not pass the interceptor's gate: protect it here, one-way
                    from context_compiler.content_protect import protect_text
                    row = {**row, "original": protect_text(row["original"]),
                           "compressed": protect_text(row["compressed"]), "protection": "redacted",
                           "restorable": False}
                if row.get("protection") not in ("encrypted", "sealed"):  # those hold ciphertext / a hash view only
                    original = redact_secrets(row["original"])
                    compressed = (original if row["compressed"] == row["original"]
                                  else redact_secrets(row["compressed"]))
                    row = {**row, "original": original, "compressed": compressed}
            groups[kind].append(row)
        # cc_runs upserts lock their rows: take them in one global order (run_id) so two writers
        # (proxy processes) can't deadlock. Stable sort: deltas of one run stay FIFO.
        groups[_RUN].sort(key=lambda r: str(r.get("run_id") or ""))
        return groups

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait (at most `timeout` seconds) until every queued row has been written
        or has failed. Returns True when the queue drained in time."""
        with self._count_lock:
            self._flushing += 1
        try:
            end = time.monotonic() + max(0.0, timeout)
            while self._q.unfinished_tasks:
                if time.monotonic() >= end or not self._writer.is_alive():
                    return False
                time.sleep(0.005)
            return True
        finally:
            with self._count_lock:
                self._flushing -= 1

    schema_state = None  # applied | checked | lock_timeout (/__cc_status.recording.schema)
    schema_version = None  # the version cc_schema_version records after this start (migrations.py)

    def _ensure_schema(self) -> None:
        """Create tables and indexes if they don't exist (idempotent), one process at a time (SCHEMA_LOCK_SQL). Each
        ALTER TABLE ... ADD COLUMN takes a brief ACCESS EXCLUSIVE lock: under lock_timeout 5 s (a long query on the
        table, e.g. the dashboard's, must never stall proxy startup), retried 3 times, then fail open: the proxy
        starts on the columns it already has (schema_state lock_timeout; each feature detects its columns).

        Schema version (migrations.py), in the same transaction: a database newer than this build refuses the start
        (SchemaVersionError, before any DDL); otherwise the baseline is recorded in cc_schema_version and pending
        numbered migrations are applied. With CC_SCHEMA_AUTO_MIGRATE=0 no DDL runs here at all: the schema must be
        current (`agentqila db migrate --apply` ran), else SchemaVersionError names that command."""
        from context_compiler import migrations
        if not SCHEMA_SQL:
            logger.warning("No schema SQL available — skipping schema creation")
            return
        if not migrations.ddl_enabled():
            try:
                with self._pool.connection() as conn:
                    plan = migrations.require_current(conn)
                    conn.rollback()
            except migrations.SchemaVersionError as e:
                logger.error("schema check failed, not starting on this database: %s", e)
                raise
            self.schema_state, self.schema_version = "checked", plan["to"]
            return
        for attempt in range(3):
            try:
                with self._pool.connection() as conn:
                    conn.execute("SET LOCAL lock_timeout = '5s'")
                    conn.execute(SCHEMA_LOCK_SQL)
                    stale_core = False
                    try:
                        migrations.check(conn)  # a newer database: refused before any DDL
                    except migrations.SchemaVersionError as e:
                        if e.action != "core_stale":
                            raise
                        stale_core = True  # a core built before the decision existed: the DDL as before, no record
                        logger.warning("schema version not recorded: %s", e)
                    conn.execute(SCHEMA_SQL)
                    plan = {"to": None, "applied": []} if stale_core else migrations.start_up(conn)
                    conn.commit()
                self.schema_state, self.schema_version = "applied", plan["to"]
                if plan["applied"]:
                    logger.info("schema version %s recorded (applied: %s)", plan["to"],
                                ", ".join(str(v) for v in plan["applied"]))
                return
            except migrations.SchemaVersionError as e:
                logger.error("schema check failed, not starting on this database: %s", e)
                raise
            except Exception as e:
                names = {c.__name__ for c in type(e).__mro__}
                if not names & {"LockNotAvailable", "QueryCanceled"}:
                    raise
                self.schema_state = "lock_timeout"
                logger.warning("schema not applied (a lock was not granted in 5 s), attempt %d of 3", attempt + 1)
                time.sleep(1.0 + attempt)
        logger.error("schema not applied after 3 attempts: the proxy runs on the columns the database already has")

    def emit(self, packet: TelemetryPacket) -> None:
        """Queue a telemetry packet for cc_telemetry (written by the background writer)."""
        try:
            self._enqueue(_TELEMETRY, self._private_ids(self._packet_to_params(packet)))
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_span(self, span_data: dict) -> None:
        """Queue a span for cc_spans. Called at start (no end_time) and end (with stats,
        aggregated from the span's cc_telemetry rows when the end is written)."""
        try:
            if span_data.get("is_start", False):
                row = {"parent_span_id": None, "conversation_id": "", "kind": "run", "name": "", "turn_seq": None,
                       "command_head": None, **span_data, "metadata": span_data.get("metadata", "{}"),
                       "run_id": span_data.get("run_id") or None}
                self._enqueue(_SPAN_START, row)
            else:
                self._enqueue(_SPAN_END, {"is_error": None, **span_data})
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_content(self, packet_id: str, source_type: str, source_name: str,
                     original: str, compressed: str, original_tokens: int, compressed_tokens: int,
                     protection: str | None = None, restorable: bool = False) -> None:
        """Queue a content pair for cc_content. `protection` names how the interceptor's gate protected it; None means
        it did not go through the gate, and the writer protects it (one-way) before it is stored."""
        self._enqueue(_CONTENT, {"packet_id": packet_id, "source_type": source_type, "source_name": source_name,
                                 "original": original, "compressed": compressed,
                                 "original_tokens": original_tokens, "compressed_tokens": compressed_tokens,
                                 "protection": protection, "restorable": bool(restorable)})

    def emit_run(self, delta: Dict[str, Any]) -> None:
        """Queue one request's cc_runs delta (runs.run_delta); the writer adds it to the run's totals."""
        try:
            if not delta.get("run_id"):
                raise ValueError("run delta without run_id")
            now = time.time()
            row = {**_RUN_DEFAULTS, "started_at": now, "ended_at": now,
                   **{k: v for k, v in delta.items() if v is not None}}
            row["parent_run_id"] = delta.get("parent_run_id") or None
            for key, width in _RUN_TEXT_WIDTHS:
                if isinstance(row.get(key), str) and len(row[key]) > width:
                    row[key] = row[key][:width]
            self._enqueue(_RUN, row)
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_guard_event(self, row: Dict[str, Any]) -> None:
        """Queue one runaway-guard warning or block for cc_guard_events (background writer; never blocks/raises).
        A row with a `workspace` (shared mode) and a request id also records the request's workspace, so the
        workspace's Guard view shows an event with no run (an OpenAI-path budget event)."""
        try:
            from context_compiler.secret_redact import redact_secrets
            ws = str(row.get("workspace") or "")[:48] or None  # the event's own workspace, else the thread's
            self._enqueue(_GUARD, {
                "run_id": row.get("run_id") or None, "root_run_id": row.get("root_run_id") or None,
                "request_id": row.get("request_id") or None, "kind": str(row.get("kind") or "")[:32],
                "action": str(row.get("action") or "")[:8],
                "message": redact_secrets(str(row.get("message") or ""))[:1000],
                "usd": float(row.get("usd") or 0.0)}, workspace=ws)
            if row.get("workspace") and row.get("request_id"):
                self._enqueue(_GUARD_WS, {"request_id": row["request_id"],
                                          "workspace_id": str(row["workspace"])[:48]}, workspace=ws)
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_cache_miss(self, row: Dict[str, Any]) -> None:
        """Queue one prompt-cache miss for cc_cache_misses (background writer; never blocks/raises). Content-free."""
        try:
            est = row.get("est_usd")
            self._enqueue(_CACHE_MISS, {
                "run_id": row.get("run_id") or None, "root_run_id": row.get("root_run_id") or None,
                "request_id": row.get("request_id") or None, "conversation_id": str(row.get("conversation_id") or "")[:64],
                "model": str(row.get("model") or "")[:100], "cause": str(row.get("cause") or "unknown")[:24],
                "action": str(row.get("action") or "")[:12], "prefix_tokens": max(0, int(row.get("prefix_tokens") or 0)),
                "est_usd": None if est is None else float(est), "priced": bool(row.get("priced")),
                "ttl_1h": bool(row.get("ttl_1h"))})
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_plan_snapshot(self, row: Dict[str, Any]) -> None:
        """Queue one plan snapshot for cc_plan_snapshots (background writer; never blocks/raises). Counts and status
        codes only. Attributed to the workspace of the calling thread, like emit_cache_miss."""
        try:
            n = lambda k: max(0, int(row.get(k) or 0))  # noqa: E731
            turn = row.get("turn_seq")
            self._enqueue(_PLAN, {
                "run_id": str(row["run_id"]), "span_id": row.get("span_id") or None,
                "turn_seq": None if turn is None else int(turn),
                "tool": str(row.get("tool") or "")[:24], "kind": str(row.get("kind") or "")[:12],
                "items": n("items"), "pending": n("pending"), "in_progress": n("in_progress"),
                "completed": n("completed"), "other": n("other"),
                "statuses": [int(x) for x in (row.get("statuses") or [])][:500]})
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_compression_shadow(self, row: Dict[str, Any]) -> None:
        """Queue one aggregate row for cc_compression_shadow (additive upsert; never blocks/raises). Counts only: the
        columns are fixed, nothing from a request's text can reach them."""
        try:
            n = lambda k: max(0, int(row.get(k) or 0))  # noqa: E731
            buckets = list(row.get("recall_buckets") or [])[:10]
            buckets += [0] * (10 - len(buckets))
            out = {"workspace_id": str(row.get("workspace_id") or "")[:48], "hour": float(row["hour"]),
                   "sub_kind": str(row.get("sub_kind") or "")[:24], "technique": str(row.get("technique") or "")[:24],
                   "cache_state": str(row.get("cache_state") or "unknown")[:8],
                   **{k: n(k) for k in _SHADOW_COUNTS if not k.startswith("recall_b") and k != "usd_save_micro"},
                   "usd_save_micro": int(row.get("usd_save_micro") or 0),
                   **{f"recall_b{i}": max(0, int(buckets[i] or 0)) for i in range(10)}}
            self._enqueue(_SHADOW, out, workspace=out["workspace_id"])
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_quality_signals(self, row: Dict[str, Any]) -> None:
        """Queue one aggregate row for cc_quality_signals (additive upsert; never blocks/raises). Counts only."""
        try:
            n = lambda k: max(0, int(row.get(k) or 0))  # noqa: E731
            self._enqueue(_QUALITY, {
                "window_start": float(row["window_start"]), "scope": str(row.get("scope") or "workspace")[:12],
                "workspace_id": str(row.get("workspace_id") or "")[:48], "run_id": str(row.get("run_id") or "")[:64],
                "feature": str(row.get("feature") or "stale_truncate")[:32], "arm": str(row.get("arm") or "MAIN")[:8],
                **{k: n(k) for k in ("requests", "retries", "calls", "rework", "refetch", "results", "errors", "cuts",
                                     "cost_units")}}, workspace=str(row.get("workspace_id") or ""))
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_llm_usage(self, row: Dict[str, Any]) -> None:
        """Record one real LLM call's token usage (see llm_usage.usage_row). A mandatory record (hardening D8): when
        the database cannot be reached the row goes to the outbox (when one is attached) and is replayed later,
        idempotently by `idem_key`; other failures raise as before."""
        row = {k: v for k, v in row.items() if k in USAGE_PAYLOAD_KEYS}
        if not row.get("idem_key"):  # unique per call (never a shared discriminator): see outbox.new_key
            from context_compiler.outbox import Outbox as _Outbox
            row["idem_key"] = _Outbox.new_key("usage", row.get("request_id"))
        try:
            self._insert_usage(row)
        except Exception as e:
            if self.outbox is None or not _is_connection_error(e):
                raise
            if not self.outbox.append("usage", row["idem_key"], row):
                self.outbox_appended_failed += 1
                raise


    _dsn = None

    idem_index_state = "missing"  # valid | building | invalid | owner_denied | missing | error (/__cc_status)
    _idem_column = False
    _idem_thread = None

    _IDEM_PROGRESS_SQL = """SELECT 1 FROM pg_stat_progress_create_index p
        WHERE p.relid = to_regclass('cc_llm_usage') AND p.pid <> pg_backend_pid()"""
    _IDEM_VALID_SQL = """SELECT i.indisvalid AND i.indisready FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        WHERE c.relname = %s AND c.relnamespace = current_schema()::regnamespace"""

    def _ensure_idem_index(self) -> None:
        """One-off migration, best effort, OFF the startup path (a background thread): the idem_key unique index,
        built CONCURRENTLY on an autocommit connection (never inside schema.sql's transaction) with lock_timeout 5 s
        and statement_timeout 60 s, so a hung build cannot stall the proxy. An index left invalid by a failed build
        (indisvalid / indisready false) is dropped CONCURRENTLY and rebuilt. Until it is valid the dedup is off and
        idem_key is not set; the state is in /__cc_status.recording.idem_index."""
        if not self._dsn or not HAS_PSYCOPG:
            return
        try:  # already valid (the usual restart): nothing to build, never reported as building
            with self._direct() as conn:
                row = conn.execute(self._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
            if row and row[0]:
                self.idem_index_state = "valid"
                return
        except Exception:
            pass
        self.idem_index_state = "building"

        def build():
            try:
                with self._direct(autocommit=True) as conn:
                    conn.execute("SET lock_timeout = '5s'")
                    conn.execute("SET statement_timeout = '60s'")
                    if conn.execute(self._IDEM_PROGRESS_SQL).fetchone() is not None:
                        # another replica is building it right now: never drop its work; check again next start
                        self.idem_index_state = "building_elsewhere"
                        return
                    row = conn.execute(self._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
                    if row is not None and not row[0]:
                        self.idem_index_state = "invalid"
                        conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {USAGE_IDEM_INDEX}")
                        row = None
                    if row is None:
                        self.idem_index_state = "building"
                        # no statement timeout for the build itself (a large table can take long; a timed-out
                        # concurrent build would leave an invalid index); the lock wait stays bounded at 5 s
                        conn.execute("SET statement_timeout = 0")
                        conn.execute(f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {USAGE_IDEM_INDEX} "
                                     "ON cc_llm_usage (idem_key) WHERE idem_key IS NOT NULL")
                        conn.execute("SET statement_timeout = '60s'")
                    ok = conn.execute(self._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
                valid = bool(ok and ok[0])
                self.idem_index_state = "valid" if valid else "invalid"
                self._usage_idem = bool(self._idem_column and valid)
            except Exception as e:
                names = {c.__name__ for c in type(e).__mro__}
                self.idem_index_state = "owner_denied" if "InsufficientPrivilege" in names else "error"
                logger.warning("cc_llm_usage idem_key index not ready (%s): replays are not deduplicated",
                               type(e).__name__)

        self._idem_thread = threading.Thread(target=build, name="cc-idem-index", daemon=True)
        self._idem_thread.start()

    def wait_idem_index(self, timeout: float = 60.0) -> str:
        """Wait for the background index build (tests, tools); returns the state."""
        if self._idem_thread is not None:
            self._idem_thread.join(timeout)
        return self.idem_index_state

    def _idem_index_exists(self) -> bool:
        """True only for a VALID and READY index (a failed concurrent build leaves an invalid one)."""
        try:
            with self._pool.connection() as conn:
                row = conn.execute(self._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
                conn.rollback()
            valid = bool(row and row[0])
            if valid:
                self.idem_index_state = "valid"
            return valid
        except Exception:
            return False

    @contextlib.contextmanager
    def replay_session(self):
        """One direct connection for a whole outbox replay pass; yields write(kind, payload). A data or constraint
        error raises outbox.DataError (the row counts toward quarantine); anything else outbox.ConnError."""
        from context_compiler import outbox as _outbox
        try:
            cm = self._replay_connection()
            conn = cm.__enter__()
        except Exception as e:
            raise _outbox.ConnError() from e
        try:
            sql_of = dict(getattr(self, "_write_order", _WRITE_ORDER))

            def check_audit(payload):
                """A malformed decision record is the record's fault (DataError, quarantined after 5): an unknown
                table, no row, a missing or unknown column, a value that is not a plain JSON scalar."""
                if not isinstance(payload, dict) or payload.get("t") not in MANDATORY_BATCH_KINDS:
                    raise _outbox.DataError("unknown_table")
                row = payload.get("row")
                if not isinstance(row, dict) or set(row) != _columns_of(sql_of[payload["t"]]):
                    raise _outbox.DataError("columns")
                if not all(isinstance(v, _PLAIN_VALUE) for v in row.values()):
                    raise _outbox.DataError("value_type")
                return sql_of[payload["t"]], row

            def check_usage(payload):
                """A malformed usage record is the record's fault too: not a dict, an unknown key, a missing
                required column, or a value that is not a plain JSON scalar."""
                if not isinstance(payload, dict) or not set(payload) <= USAGE_PAYLOAD_KEYS:
                    raise _outbox.DataError("columns")
                if not USAGE_REQUIRED_KEYS <= set(payload):
                    raise _outbox.DataError("missing_column")
                if not all(isinstance(v, _PLAIN_VALUE) for v in payload.values()):
                    raise _outbox.DataError("value_type")

            def write(kind, payload):
                if kind == "audit":
                    sql, row = check_audit(payload)  # before any SQL runs
                elif kind == "usage":
                    check_usage(payload)
                else:
                    raise _outbox.DataError("unknown_kind")
                try:
                    if kind == "audit":  # a decision row (D7): the same insert the batch writer runs
                        with conn.cursor() as cur:
                            cur.executemany(sql, [row])
                        conn.commit()
                        return
                    self._insert_usage(payload, conn=conn)
                except Exception as e:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    if _is_data_error(e) or isinstance(e, (KeyError, TypeError)) or "cannot adapt" in str(e):
                        raise _outbox.DataError() from e  # the record's own fault, client side or server side
                    raise _outbox.ConnError() from e  # the database or its schema: retried, never quarantined
            yield write
        finally:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass

    def _direct(self, **kw):
        """A direct connection from the DSN: its own connect_timeout when it names one, else 3 s."""
        import psycopg
        try:
            from psycopg.conninfo import conninfo_to_dict
            has = "connect_timeout" in conninfo_to_dict(self._dsn)
        except Exception:
            has = False
        return psycopg.connect(self._dsn, **({} if has else {"connect_timeout": 3}), **kw)

    def _replay_connection(self):
        """The outbox replay's connection: a direct one from the DSN, so a replay never waits behind the pool's
        reconnect backoff; the pool (short wait) when the sink was given a pool."""
        if self._dsn and HAS_PSYCOPG:
            return self._direct()
        return self._pool.connection(timeout=5.0)

    _idem_recheck_at = 0.0

    def ping(self) -> bool:
        """A cheap database check for the outbox replay. Never raises. A good ping also re-evaluates the dedup when
        it is off (a transient failure of the column or index lookup must not keep it off for the whole run)."""
        try:
            with self._replay_connection() as conn:
                conn.execute("SELECT 1")
        except Exception:
            return False
        if not self._usage_idem and time.monotonic() >= self._idem_recheck_at:
            self._idem_recheck_at = time.monotonic() + 60.0
            try:
                column, valid = self._idem_lookup()
                self._idem_column = column
                self._usage_idem = bool(column and valid)
                if valid:
                    self.idem_index_state = "valid"
            except Exception:
                pass
        return True

    def _idem_lookup(self):
        """(idem_key column present, index valid and ready), straight from the catalog."""
        with self._pool.connection() as conn:
            col = conn.execute("""SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                AND table_name = 'cc_llm_usage' AND column_name = %s""", (USAGE_IDEM_COLUMN,)).fetchone()
            row = conn.execute(self._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
            conn.rollback()
        return col is not None, bool(row and row[0])

    def idem_status(self) -> str:
        """The index state for /__cc_status: never `valid` while the dedup is off (`valid_dedup_off`)."""
        st = self.idem_index_state
        return "valid_dedup_off" if st == "valid" and not self._usage_idem else st

    def _insert_usage(self, row: Dict[str, Any], conn=None) -> None:
        row = {"agent_id": "", "span_id": None, "request_bytes_original": 0, "request_bytes_sent": 0,
               "cache_write_1h_tokens": 0, "request_id": None, "turn_seq": None, "latency_ms": None,
               "thinking_tokens": 0, "text_tokens": 0, "tool_tokens": 0, "output_split_basis": "", "harness": "",
               **row, "run_id": row.get("run_id") or None}
        # an oversized label must never fail the INSERT and lose the call's usage row
        row["output_split_basis"] = str(row["output_split_basis"] or "")[:12]
        row["harness"] = str(row["harness"] or "")[:16]
        # latency_ms only when measured, so a database without the column (schema.sql not applied
        # since it was added) still records usage.
        lat = row["latency_ms"] is not None
        # estimated (C3 R4): the proxy's estimate of a streamed Responses call without usage; written only when set,
        # for the same reason as latency_ms
        est = bool(row.get("estimated"))
        row["estimated"] = est
        # measured output timing (streamed block times): all four columns only when measured; else they stay NULL
        tim = self._usage_timing and row.get("output_timing_basis") == "measured" and all(
            isinstance(row.get(k), int) for k in ("thinking_ms", "answer_ms", "tool_request_ms"))
        tcols = ", thinking_ms, answer_ms, tool_request_ms, output_timing_basis" if tim else ""
        tvals = ", %(thinking_ms)s, %(answer_ms)s, %(tool_request_ms)s, %(output_timing_basis)s" if tim else ""
        # stream completion (hardening Task 8, D5/D10): streams only, when the columns exist
        if self._usage_completion and isinstance(row.get("completion"), str):
            for k, n in (("completion", 16), ("termination", 32), ("usage_basis", 16)):
                row[k] = str(row.get(k) or "")[:n] or None
            tcols += ", completion, termination, usage_basis"
            tvals += ", %(completion)s, %(termination)s, %(usage_basis)s"
        if self._usage_upstream and row.get("upstream_id"):  # plan 2026-11-08 S6, when the columns exist
            row["upstream_id"], row["unpriced"] = str(row["upstream_id"])[:40], bool(row.get("unpriced"))
            tcols += ", upstream_id, unpriced"
            tvals += ", %(upstream_id)s, %(unpriced)s"
        ov = row.get("proxy_overhead_ms")  # written only when measured (> 0): 0 and NULL both mean "not recorded"
        if self._usage_overhead and isinstance(ov, (int, float)) and not isinstance(ov, bool) and ov > 0:
            row["proxy_overhead_ms"] = round(float(ov), 1)
            tcols += ", proxy_overhead_ms"
            tvals += ", %(proxy_overhead_ms)s"
        idem = self._usage_idem and isinstance(row.get("idem_key"), str) and row["idem_key"]
        if idem:  # hardening D8: a replay (or a second attempt) of the same row is never a second row
            tcols += ", idem_key"
            tvals += ", %(idem_key)s"
        with (contextlib.nullcontext(conn) if conn is not None else self._pool.connection()) as conn:
            conn.execute(
                """INSERT INTO cc_llm_usage (agent_id, span_id, model, input_tokens, cache_read_tokens,
                    cache_write_tokens, cache_write_1h_tokens, output_tokens, request_bytes_original,
                    request_bytes_sent, request_id, run_id, turn_seq, thinking_tokens, text_tokens, tool_tokens,
                    output_split_basis, harness""" + (", latency_ms" if lat else "")
                + (", estimated" if est else "") + tcols + """)
                VALUES (%(agent_id)s, %(span_id)s, %(model)s, %(input_tokens)s, %(cache_read_tokens)s,
                    %(cache_write_tokens)s, %(cache_write_1h_tokens)s, %(output_tokens)s,
                    %(request_bytes_original)s, %(request_bytes_sent)s, %(request_id)s, %(run_id)s, %(turn_seq)s,
                    %(thinking_tokens)s, %(text_tokens)s, %(tool_tokens)s, %(output_split_basis)s, %(harness)s"""
                + (", %(latency_ms)s" if lat else "") + (", %(estimated)s" if est else "") + tvals + ")"
                + (" ON CONFLICT DO NOTHING" if idem else ""),
                row,
            )
            conn.commit()

    def emit_debug_hold(self, run_id: Any, held_s: float, outcome: str) -> bool:
        """One cc_debug_holds row for a request the debug mode held and released (the Overview "Held requests per day"
        trend). Never raises: a missing table or a database error is logged by type and answered False, so the request
        that was held is never affected by the record of it."""
        try:
            held = max(0.0, float(held_s))
            with self._pool.connection() as conn:
                conn.execute("INSERT INTO cc_debug_holds (run_id, held_s, outcome) VALUES (%s, %s, %s)",
                             (str(run_id) if run_id else None, round(held, 3), str(outcome or "")[:16]))
                conn.commit()
            return True
        except Exception as e:  # noqa: BLE001 - fail open
            logger.warning("debug hold not recorded: %s", type(e).__name__)
            return False

    def emit_trace_steps(self, rows: list) -> None:
        """Insert one request's execution-trace rows in a single transaction."""
        if not rows:
            return
        rows = [{"turn_seq": None, **r, "run_id": r.get("run_id") or None} for r in rows]
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO cc_trace_steps (request_id, conversation_id, agent_id, span_id, seq,
                        component, action, decision, tokens_before, tokens_after, duration_ms, detail, run_id, turn_seq)
                    VALUES (%(request_id)s, %(conversation_id)s, %(agent_id)s, %(span_id)s, %(seq)s,
                        %(component)s, %(action)s, %(decision)s, %(tokens_before)s, %(tokens_after)s,
                        %(duration_ms)s, %(detail)s::jsonb, %(run_id)s, %(turn_seq)s)""",
                    rows,
                )
            conn.commit()

    def emit_run_workspace(self, row: Dict[str, Any]) -> None:
        """Write a root run's attribution (workspace_store.attribute_run: cc_run_workspaces and, for a token's run,
        cc_run_namespaces; both ON CONFLICT DO NOTHING). TraceWriter thread; ids only, never a credential."""
        from context_compiler.workspace_store import attribute_run
        with self._pool.connection() as conn:
            attribute_run(conn, row)
            conn.commit()

    def emit_run_project(self, row: Dict[str, Any]) -> None:
        """Write a root run's project and conversation (project_store.attribute_run: cc_run_projects, ON CONFLICT DO
        NOTHING). TraceWriter thread; ids only."""
        from context_compiler.project_store import attribute_run
        with self._pool.connection() as conn:
            attribute_run(conn, row)
            conn.commit()

    def emit_tool_decisions(self, rows: list) -> None:
        """Insert one request's cc_tool_decisions rows in a single transaction (TraceWriter thread)."""
        if not rows:
            return
        from context_compiler.tool_decisions_store import INSERT_SQL, insert_params
        params = [insert_params(r) for r in rows]
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(INSERT_SQL, params)
            conn.commit()

    def emit_attachment_events(self, rows: list) -> None:
        """Insert one request's cc_attachment_events rows in a single transaction (TraceWriter thread)."""
        if not rows:
            return
        from context_compiler.attachments_store import INSERT_SQL, insert_params
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(INSERT_SQL, [insert_params(r) for r in rows])
            conn.commit()

    def emit_handoff_decision(self, record: Dict[str, Any]) -> None:
        """Store one governed-handoff decision record (cc-handoff-gov; it never holds content) in
        cc_handoff_decisions. Synchronous: imports are rare and the record is the audit trail. A repeated
        decision_id is ignored, so a retry never duplicates a row."""
        import json as _json
        params = {k: _need(record, k) for k in ("decision_id", "project", "package_id", "sender", "recipient",
                                                "verdict", "verified")}
        params["policy_digest"] = _need(_need(record, "policy"), "digest")
        params["expires_at"] = int(record.get("expires_at", 0))
        params["record"] = _json.dumps(record, sort_keys=True)
        with self._pool.connection(timeout=HANDOFF_POOL_TIMEOUT_S) as conn:
            conn.execute(
                """INSERT INTO cc_handoff_decisions (decision_id, project, package_id, sender, recipient, verdict,
                    verified, policy_digest, expires_at, record)
                VALUES (%(decision_id)s, %(project)s, %(package_id)s, %(sender)s, %(recipient)s, %(verdict)s,
                    %(verified)s, %(policy_digest)s, %(expires_at)s, %(record)s::jsonb)
                ON CONFLICT (decision_id) DO NOTHING""",
                params,
            )
            conn.commit()

    def handoff_records(self, project: str, now: Optional[int] = None) -> Tuple[str, int]:
        """What a restarting handoff governor needs for `project`: `(records_json, total_count)`. records_json is a
        JSON array of the stored decision records that still matter: every non-block decision whose package has not
        expired at `now` (default: the current time; the replay set) plus every block decision newer than the
        project's latest `clear_blocked` watermark (the blocked set; an operator's clear survives a restart).
        total_count is every decision ever stored for the project, the governor's decision-id floor. Only selects;
        the rebuild is Rust's (`HandoffGovernor.restore_from_records`)."""
        import time as _time
        at = int(_time.time()) if now is None else int(now)
        with self._pool.connection(timeout=HANDOFF_POOL_TIMEOUT_S) as conn:
            mark = conn.execute(
                "SELECT COALESCE(MAX(watermark), 0) FROM cc_handoff_operator_events "
                "WHERE project = %s AND action = 'clear_blocked'", (project,)).fetchone()[0]
            rows = conn.execute(
                """SELECT record::text FROM cc_handoff_decisions
                WHERE project = %s
                  AND ((verdict = 'block' AND id > %s) OR (verdict <> 'block' AND expires_at > %s))
                ORDER BY id""",
                (project, mark, at),
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) FROM cc_handoff_decisions WHERE project = %s", (project,)).fetchone()[0]
        return "[" + ",".join(r[0] for r in rows) + "]", int(total)

    def emit_handoff_operator_event(self, record: Dict[str, Any]) -> None:
        """Store an operator action on the handoff governor (clearing the blocked set): project, actor, action,
        reason, the number of entries cleared and, as `watermark`, the project's highest decision row id at that moment
        (`handoff_records` restores only blocks above the latest one). Content never appears. Synchronous; a failure propagates so the
        caller does not clear anything it could not audit."""
        import json as _json
        params = {"project": _need(record, "project"), "actor": _need(record, "actor"),
                  "action": _need(record, "action"), "reason": _need(record, "reason"), "cleared_entries": int(record.get("cleared_entries", 0)),
                  "record": _json.dumps(record, sort_keys=True)}
        with self._pool.connection(timeout=HANDOFF_POOL_TIMEOUT_S) as conn:
            # The watermark is read in the same statement as the insert: the project's newest decision row now.
            conn.execute(
                """INSERT INTO cc_handoff_operator_events (project, actor, action, reason, cleared_entries, watermark, record)
                VALUES (%(project)s::varchar, %(actor)s, %(action)s, %(reason)s, %(cleared_entries)s,
                    (SELECT COALESCE(MAX(id), 0) FROM cc_handoff_decisions WHERE project = %(project)s::varchar),
                    %(record)s::jsonb)""",
                params,
            )
            conn.commit()

    def emit_guardrail(self, event: Dict[str, Any]) -> None:
        """Queue one guardrail firing for cc_guardrail_events (background writer; never blocks/raises). Content-free:
        rule name, action, source, ids. `detail` is stored only when given (the interceptor passes none)."""
        try:
            from context_compiler.secret_redact import redact_secrets
            self._enqueue(_GUARDRAIL, {
                "packet_id": event.get("packet_id") or None, "agent_id": str(event.get("agent_id") or "")[:255],
                "timestamp": float(event.get("timestamp") or time.time()),
                "rule_name": str(event.get("rule_name") or "")[:255], "action_taken": str(event.get("action_taken") or "")[:20],
                "source_type": str(event.get("source_type") or "")[:20],
                "source_name": (str(event["source_name"])[:255] if event.get("source_name") else None),
                "detail": (redact_secrets(str(event["detail"]))[:1000] if event.get("detail") else None),
                "run_id": event.get("run_id") or None, "turn_seq": event.get("turn_seq")})
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_breakpoint_event(self, event: Dict[str, Any]) -> None:
        """Queue one breakpoint hit / resolution for cc_breakpoint_events (background writer; never blocks/raises).
        Content-free: ids, the condition's name and trigger, mode, action, resolution, pause time, and the run."""
        try:
            import json as _json
            detail = {"condition": str(event.get("condition") or "")[:255], "run_id": event.get("run_id") or None}
            self._enqueue(_BREAKPOINT, {
                "breakpoint_id": event["breakpoint_id"], "span_id": event.get("span_id") or None,
                "packet_id": event.get("packet_id") or None, "agent_id": str(event.get("agent_id") or "")[:255],
                "trigger_type": str(event.get("trigger") or "")[:50], "trigger_detail": _json.dumps(detail),
                "mode": str(event.get("mode") or "dev")[:10], "action_taken": str(event.get("action_taken") or "")[:50],
                "resolution": (str(event["resolution"])[:50] if event.get("resolution") else None),
                "pause_duration_ms": event.get("pause_duration_ms")})
        except Exception:
            with self._count_lock:
                self.dropped += 1

    def emit_cbe_evaluation(
        self,
        evaluation: Dict[str, Any],
        packet_id: Optional[str],
        span_id: Optional[str],
        agent_id: str,
        timestamp: float,
        run_id: Optional[str] = None,
        turn_seq: Optional[int] = None,
        prompt_kind: Optional[str] = None,
    ) -> None:
        """Write a CBE evaluation result (from `context_compiler.cbe.evaluate_for_storage`)
        to cc_cbe_evaluations.

        `evaluation` is the flat dict `evaluate_for_storage` returns — this method
        adapts its keys to the INSERT's params, adding the caller-supplied
        packet_id/span_id/agent_id/timestamp (evaluate_for_storage's own return
        value has no notion of which packet/span/agent/when it was for — that's
        the caller's context, not CBE's).
        """
        import json as _json
        # Scores are on 0..1. Anything materially outside (e.g. a 0-100 fixture) would skew every average, so it is
        # never stored; float32 rounding (1.0000001) is clamped.
        evaluation = dict(evaluation)
        for _k in ("overall_score", "groundedness_score", "hallucination_score", "relevancy_score", "policy_score"):
            _v = evaluation.get(_k)
            if _v is None:
                continue
            if not (-1e-4 <= float(_v) <= 1.0001):
                raise ValueError(f"CBE {_k}={_v!r} is outside 0..1; evaluation not stored")
            evaluation[_k] = min(1.0, max(0.0, float(_v)))
        params = {
            "packet_id": packet_id if packet_id else None,
            "span_id": span_id if span_id else None,
            "agent_id": agent_id,
            "timestamp": timestamp,
            "run_id": run_id or None,
            "turn_seq": turn_seq,
            # who wrote the instruction the evaluation was judged against (a label, never text)
            "prompt_kind": str(prompt_kind)[:24] if prompt_kind else None,
            "overall_score": evaluation.get("overall_score"),
            "groundedness_score": evaluation.get("groundedness_score"),
            "hallucination_score": evaluation.get("hallucination_score"),
            "relevancy_score": evaluation.get("relevancy_score"),
            "policy_score": evaluation.get("policy_score"),
            "policy_violation_count": len(evaluation.get("policy_violations") or []),
            "signal_count": evaluation.get("signal_count", 0),
            "latency_us": evaluation.get("latency_us"),
            # The breakdown holds text derived from the prompt, tool arguments and reply: it follows the privacy mode
            # (Standard: PII and secrets redacted; Encrypted / Sealed: a length-and-hash view per string, no text).
            "breakdown": _json.dumps(_protect_breakdown(evaluation.get("breakdown", {}))),
        }
        with self._pool.connection() as conn:
            conn.execute(INSERT_CBE_EVALUATION_SQL, params)
            conn.commit()

    # ── PII vault (see python/context_compiler/vault.py's PiiVault / ────────
    # ── PostgresVaultStore) ──────────────────────────────────────────────────
    # Scoped per `conversation_id` so one conversation's minted tokens can
    # never be looked up (and detokenized) through another conversation's
    # vault — see the schema.sql comment on cc_pii_vault for why.

    def vault_put(self, conversation_id: str, token: str, encrypted_value: str) -> None:
        """Store `token -> encrypted_value` for this conversation. A no-op
        if the token is already stored (same value always tokenizes to the
        same token, so a repeat is expected, not an error)."""
        with self._pool.connection() as conn:
            conn.execute(
                """INSERT INTO cc_pii_vault (conversation_id, token, encrypted_value)
                   VALUES (%(conversation_id)s, %(token)s, %(encrypted_value)s)
                   ON CONFLICT (conversation_id, token) DO NOTHING""",
                {"conversation_id": conversation_id, "token": token, "encrypted_value": encrypted_value},
            )
            conn.commit()

    def vault_contains(self, conversation_id: str, token: str) -> bool:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM cc_pii_vault WHERE conversation_id = %s AND token = %s",
                (conversation_id, token),
            ).fetchone()
            return row is not None

    def vault_get(self, conversation_id: str, token: str) -> Optional[str]:
        """Return the stored encrypted value for `token`, or `None` if this
        conversation never minted it."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT encrypted_value FROM cc_pii_vault WHERE conversation_id = %s AND token = %s",
                (conversation_id, token),
            ).fetchone()
            return row[0] if row else None

    def vault_keys(self, conversation_id: str) -> list:
        """All tokens minted so far for this conversation — what
        `PiiVault.detokenize` scans a response against."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT token FROM cc_pii_vault WHERE conversation_id = %s",
                (conversation_id,),
            ).fetchall()
            return [r[0] for r in rows]

    def purge_old_data(self, retention_days: int = 30) -> dict:
        """Delete data older than retention_days (see purge_old_rows). Returns counts of deleted rows."""
        with self._pool.connection() as conn:
            return purge_old_rows(conn, retention_days)

    def close(self, timeout: float = 5.0) -> None:
        """Write what is queued (at most `timeout` seconds), stop the writer, close the pool.
        Rows emitted after close are dropped."""
        self.flush(timeout)
        self._closed = True
        self._writer.join(timeout=1.0)
        self._pool.close()

    def __enter__(self) -> PostgresSink:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    @staticmethod
    def _private_ids(params: Dict[str, Any]) -> Dict[str, Any]:
        """`user_id` / `session_id` (SDK free text; cc_spans aggregates them from these rows) as the workspace's
        works-council mode stores them (privacy_stage: unchanged in Standard, a pseudonym in the pseudonymous modes,
        "" when one cannot be made). The workspace is the one this thread serves; local mode and unattributed rows use
        ws_default's mode (accepted, S2 ruling)."""
        from context_compiler import privacy_mode, privacy_stage
        ws = current_workspace() or privacy_mode.WS_DEFAULT
        params["user_id"] = privacy_stage.person(None, ws, params["user_id"])
        params["session_id"] = privacy_stage.session(None, ws, params["session_id"])
        return params

    @staticmethod
    def _packet_to_params(packet: TelemetryPacket) -> Dict[str, Any]:
        """Convert a TelemetryPacket to a dict of SQL parameters."""
        return {
            "packet_id": packet.packet_id,
            "agent_id": packet.agent_id,
            "environment": packet.environment,
            "timestamp": packet.timestamp,
            "input_tokens": packet.input_tokens,
            "output_tokens": packet.output_tokens,
            "compression_ratio": packet.compression_ratio,
            "quality_score": packet.quality_score,
            "latency_ms": packet.latency_ms,
            "pii_count": packet.pii_count,
            "pii_types": packet.pii_types,
            "pii_redacted": packet.pii_redacted,
            "secrets_count": packet.secrets_count,
            "blocked": packet.blocked,
            "source_type": packet.source_type,
            "source_name": packet.source_name,
            "guardrail_triggered": packet.guardrail_triggered,
            "guardrail_action": packet.guardrail_action,
            "guardrail_rule": packet.guardrail_rule,
            "span_id": packet.span_id if packet.span_id else None,
            "completeness": packet.completeness,
            "redundancy_removed": packet.redundancy_removed,
            "structure_preserved": packet.structure_preserved,
            "session_id": packet.session_id or "",
            "user_id": packet.user_id or "",
            "request_id": getattr(packet, "request_id", "") or None,
            "run_id": getattr(packet, "run_id", "") or None,
            "turn_seq": getattr(packet, "turn_seq", None),
        }
