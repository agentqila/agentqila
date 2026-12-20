"""Postgres storage for prompt versions, scores, usage and ask-first checks."""
from __future__ import annotations

from psycopg.types.json import Jsonb

from context_compiler.eval_scope import REAL_EVAL_SQL


class PromptStore:
    def __init__(self, pool):
        self._pool = pool

    @staticmethod
    def _upsert_version(conn, kind: str, agent_id: str, p: dict) -> None:
        conn.execute(
            """INSERT INTO cc_prompt_versions (hash, kind, agent_id, text, tokens)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (hash) DO UPDATE SET last_seen = NOW()""",
            (p["hash"], kind, agent_id, p["text"], p["tokens"]))

    def record_versions(self, agent_id: str, parts: dict) -> None:
        """Upsert prompt versions only, for calls with no span to attach usage to."""
        with self._pool.connection() as conn:
            for kind, p in parts.items():
                self._upsert_version(conn, kind, agent_id, p)
            conn.commit()

    def record_usage(self, span_id: str, conversation_id: str, agent_id: str, parts: dict,
                     run_id: str | None = None, turn_seq: int | None = None) -> None:
        run_id = run_id or None   # run_id is a UUID column: "" means unknown
        with self._pool.connection() as conn:
            for kind, p in parts.items():
                self._upsert_version(conn, kind, agent_id, p)
                conn.execute(
                    """INSERT INTO cc_prompt_usage (span_id, hash, kind, conversation_id, run_id, turn_seq)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (span_id, hash) DO UPDATE SET last_used = NOW(),
                         run_id = COALESCE(cc_prompt_usage.run_id, EXCLUDED.run_id),
                         turn_seq = COALESCE(EXCLUDED.turn_seq, cc_prompt_usage.turn_seq)""",
                    (span_id, p["hash"], kind, conversation_id, run_id, turn_seq))
            conn.commit()

    def scored_hashes(self, hashes: list) -> set:
        if not hashes:
            return set()
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT DISTINCT hash FROM cc_prompt_scores WHERE hash = ANY(%s)", (list(hashes),))
            return {r[0] for r in rows}

    def clarity_scored(self, hashes: list) -> set:
        if not hashes:
            return set()
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT hash FROM cc_prompt_scores WHERE dimension='clarity' AND score IS NOT NULL AND hash = ANY(%s)",
                (list(hashes),))
            return {r[0] for r in rows}

    def churn(self, hash: str) -> int:
        with self._pool.connection() as conn:
            row = conn.execute(
                """SELECT COALESCE(MAX(n), 1) - 1 FROM (
                     SELECT COUNT(DISTINCT u2.hash) AS n
                     FROM cc_prompt_usage u1
                     JOIN cc_prompt_usage u2 ON u2.conversation_id = u1.conversation_id AND u2.kind = u1.kind
                     WHERE u1.hash = %s AND u1.conversation_id <> ''
                     GROUP BY u1.conversation_id) t""", (hash,)).fetchone()
            return int(row[0])

    def save_scores(self, hash: str, dimensions: list, judge_model: str) -> None:
        from context_compiler import privacy_mode
        mode = privacy_mode.current_mode()  # a judge thread has no request: the strictest mode in force
        if mode != "standard":  # the judge's `quote` copies prompt text: keep it under the privacy mode too
            dimensions = [{**d, "findings": [
                {**f, "quote": privacy_mode.protect_text(f["quote"], mode)} if isinstance(f, dict) and f.get("quote") else f
                for f in (d.get("findings") or [])]} for d in dimensions]
        with self._pool.connection() as conn:
            for d in dimensions:
                conn.execute(
                    """INSERT INTO cc_prompt_scores (hash, dimension, score, findings, judge_model)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (hash, dimension) DO UPDATE SET score = EXCLUDED.score,
                         findings = EXCLUDED.findings, judge_model = EXCLUDED.judge_model, scored_at = NOW()""",
                    (hash, d["dimension"], d.get("score"), Jsonb(d.get("findings") or []), judge_model))
            conn.commit()

    def record_ask_first(self, e: dict) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """INSERT INTO cc_ask_first_events (span_id, conversation_id, user_hash, mode, p_ambiguous,
                     clarity, questions, action, latency_ms, run_id, turn_seq)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (e.get("span_id"), e.get("conversation_id", ""), e.get("user_hash", ""), e["mode"],
                 e.get("p_ambiguous"), e.get("clarity"), Jsonb(e.get("questions") or []), e["action"],
                 e.get("latency_ms", 0.0), e.get("run_id") or None, e.get("turn_seq")))
            conn.commit()

    def effectiveness_rows(self, min_runs: int = 5) -> list:
        """(hash, runs, version mean CBE, agent baseline mean) for versions used by >= min_runs distinct spans.

        Per-span score = mean overall_score of that span's evaluations (30 days). The baseline is the mean of
        per-span scores over ALL of the same cc_cbe_evaluations.agent_id's spans, with or without prompt usage.
        """
        with self._pool.connection() as conn:
            return conn.execute(
                """WITH q AS (
                     SELECT span_id, agent_id, AVG(overall_score) AS s FROM cc_cbe_evaluations
                     WHERE span_id IS NOT NULL AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """
                       AND timestamp >= NOW() - INTERVAL '30 days'
                     GROUP BY span_id, agent_id),
                   base AS (SELECT agent_id, AVG(s) AS b FROM q GROUP BY agent_id),
                   used AS (SELECT DISTINCT span_id, hash FROM cc_prompt_usage),
                   v AS (
                     SELECT used.hash, q.agent_id, q.s FROM used JOIN q ON q.span_id = used.span_id)
                   SELECT v.hash, COUNT(*), AVG(v.s), MAX(base.b)
                   FROM v JOIN base ON base.agent_id = v.agent_id
                   GROUP BY v.hash, v.agent_id HAVING COUNT(*) >= %s""", (min_runs,)).fetchall()
