"""Postgres storage for `cc_readiness` (task readiness B3). A database without the table (schema.sql not yet applied
on this install) writes nothing and logs once: no behaviour change until the table exists."""
from __future__ import annotations

import logging

from psycopg.types.json import Jsonb

logger = logging.getLogger("context_compiler.readiness")

#: ask-first verdict action -> readiness verdict (closed vocabulary, B3)
VERDICT_OF_ACTION = {"passed": "ready", "would_ask": "needs_clarification", "asked": "needs_clarification",
                     "error": "unavailable"}
MODES = ("off", "local", "warn", "review")
TRIGGERS = ("new_task", "material_change", "sensitive_workflow")
STATUSES = ("pending", "done", "late", "obsolete", "cancelled", "timed_out", "skipped_budget", "skipped_breaker")
VERDICTS = ("ready", "needs_clarification", "not_authorized", "capability_missing", "unavailable")

# version_seq: the seq this version already has under its key, else one more than the key's highest. The advisory
# lock (per workspace and key, for this transaction) keeps two concurrent first inserts of one key from both taking 1.
_INSERT = """
WITH seq AS (
  SELECT COALESCE(
    (SELECT version_seq FROM cc_readiness WHERE workspace_id = %(ws)s AND instruction_key = %(key)s
       AND instruction_version = %(ver)s LIMIT 1),
    (SELECT COALESCE(MAX(version_seq), 0) + 1 FROM cc_readiness WHERE workspace_id = %(ws)s
       AND instruction_key = %(key)s)) AS n)
INSERT INTO cc_readiness (workspace_id, run_id, turn_seq, span_id, instruction_key, instruction_version, version_seq,
  mode, trigger, local_results, evaluator_model, evaluator_destination, latency_ms, wait_ms, verdict, questions, status,
  evaluator_config_id, input_tokens, output_tokens, cost_usd, reason_codes, agent_acted_before_result,
  questions_protection, completed_at)
SELECT %(ws)s, %(run_id)s, %(turn_seq)s, %(span_id)s, %(key)s, %(ver)s, seq.n, %(mode)s,
  CASE WHEN seq.n > 1 THEN 'material_change' ELSE 'new_task' END, %(local)s, %(model)s, %(dest)s, %(latency_ms)s,
  %(wait_ms)s, %(verdict)s, %(questions)s, %(status)s::text,
  %(config_id)s, %(tin)s, %(tout)s, %(cost)s, %(reasons)s::text[], %(acted)s, %(qprot)s, CASE WHEN %(status)s::text = 'pending' THEN NULL ELSE NOW() END
FROM seq
RETURNING version_seq, trigger"""


class ReadinessStore:
    def __init__(self, pool):
        self._pool = pool
        self._warned_missing = False

    def record(self, row: dict):
        """Insert one assessment; (version_seq, trigger), or None when the table does not exist yet."""
        import psycopg
        for k, allowed in (("mode", MODES), ("status", STATUSES), ("verdict", VERDICTS)):
            if row.get(k) is not None and row[k] not in allowed:
                raise ValueError(f"cc_readiness {k} {row[k]!r} is not one of {allowed}")
        questions = list(row.get("questions") or [])[:3]
        from context_compiler import privacy_mode
        mode = privacy_mode.current_mode(row.get("workspace_id") or None)
        if mode != "standard":  # questions can quote the prompt (A1 gap): kept under the privacy mode
            questions = [privacy_mode.protect_text(q, mode) if isinstance(q, str) else q for q in questions]
        params = {"ws": row.get("workspace_id") or "", "run_id": row.get("run_id") or None,
                  "turn_seq": row.get("turn_seq"), "span_id": row.get("span_id") or None,
                  "key": row["instruction_key"], "ver": row["instruction_version"], "mode": row["mode"],
                  "local": Jsonb(list(row.get("local_results") or [])), "model": row.get("evaluator_model"), "dest": row.get("evaluator_destination"),
                  "latency_ms": row.get("latency_ms"), "wait_ms": row.get("wait_ms", 0),
                  "verdict": row.get("verdict"), "questions": Jsonb(questions), "status": row["status"],
                  "config_id": row.get("evaluator_config_id"), "tin": row.get("input_tokens"),
                  "tout": row.get("output_tokens"), "cost": row.get("cost_usd"),
                  "reasons": list(row.get("reason_codes") or []), "acted": row.get("agent_acted_before_result"),
                  "qprot": mode if mode in ("standard", "sealed", "encrypted") else "encrypted"}
        try:
            with self._pool.connection() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (params["ws"] + "|" + params["key"],))
                out = conn.execute(_INSERT, params).fetchone()
                conn.commit()
        except psycopg.errors.UndefinedTable:
            if not self._warned_missing:
                self._warned_missing = True
                logger.warning("cc_readiness does not exist yet (schema.sql not applied): readiness not recorded")
            return None
        return int(out[0]), out[1]

    def spent_today(self) -> dict:
        """{workspace_id: evaluator USD recorded today (UTC)}, to seed the daily budget after a restart. {} when the
        table does not exist yet."""
        import psycopg
        try:
            with self._pool.connection() as conn:
                rows = conn.execute(
                    """SELECT workspace_id, COALESCE(SUM(cost_usd), 0) FROM cc_readiness
                       WHERE created_at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
                       GROUP BY workspace_id""").fetchall()
        except psycopg.errors.UndefinedTable:
            return {}
        return {r[0]: float(r[1]) for r in rows}
