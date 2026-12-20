"""Per-run reads behind the scoped Overview, FinSecOps, Budget and Compliance pages (docs/handoff/c3-ui-scope-b4).

Every figure here is a sum over rows that carry a run id (cc_llm_usage, cc_runs, cc_guard_events, cc_tool_decisions,
cc_telemetry, and cc_content through the telemetry row of the same packet), for the run ids the caller's scope resolved
(`_DashboardDB.resolve_scope`: already limited to the caller's run set). Spend is the existing `spend` code with a run
filter, never a second cost calculation. Parts with no run key (monthly budgets, retention, the audit trail as such,
settings) are not read here: the pages keep them as overall totals. Content-free: ids, counts and token figures."""
from __future__ import annotations

#: Runs listed behind a figure (the UI says how many more there are).
LISTED = 50
#: Packet ids carried to the audit lookup.
PACKET_CAP = 5000
IDS = "%(ids)s::uuid[]"
ROOT = "COALESCE(r.parent_run_id, r.run_id)"


def _num(x) -> float:
    return float(x or 0)


def spend_by_root(conn, ids: list) -> dict:
    """{root run id: Spend} of the usage rows of these runs (lifetime), a subagent counted under its root, relays once
    (the window code's rule). The sum over the roots is the scope's spend."""
    from context_compiler import spend as sp
    return sp.spend(conn, sp.FAMILY_PRE, sp.ROOT_KEY, {"ids": ids}, post=sp.NOT_RELAY,
                    join="LEFT JOIN cc_runs r ON r.run_id = m.run_id")


def run_rows(conn, ids: list) -> dict:
    """{root: {warned, blocked, errors, requests, subagents}} from the cc_runs rows (the proxy's per-run counters)."""
    rows = conn.execute(f"""SELECT {ROOT}::text, COALESCE(SUM(r.warned), 0), COALESCE(SUM(r.blocked), 0),
        COALESCE(SUM(r.errors), 0), COALESCE(SUM(r.requests), 0), COUNT(*) FILTER (WHERE r.parent_run_id IS NOT NULL)
        FROM cc_runs r WHERE r.run_id = ANY({IDS}) GROUP BY 1""", {"ids": ids}).fetchall()
    return {r[0]: {"warned": int(r[1]), "blocked": int(r[2]), "errors": int(r[3]), "requests": int(r[4]),
                   "subagents": int(r[5])} for r in rows}


#: Kinds whose `usd` is a PREDICTED loss (what the cache loss would cost if it happened); every other kind's `usd`
#: is the threshold or limit the event crossed. Neither is spend, so they are never summed into one figure.
PREDICTED_USD_KINDS = ("cache_loss_usd", "builtin.cache_loss_usd")


def usd_label(kind: str) -> str:
    return "predicted loss" if kind in PREDICTED_USD_KINDS else "threshold or limit"


def guard_events(conn, ids: list, firings_since=None) -> dict:
    """The guard's recorded events of these runs, read from the SAME view as the global Guard page (rule firings plus
    the older cc_guard_events rows, guard_store._alias; `firings_since` = the install's first firing), by kind and
    action and per root run. `usd` of a row is a predicted loss or a threshold (see `usd_label`), never spend: the
    rows carry their own label and no total is made over kinds."""
    import psycopg
    from context_compiler import guard_store as gs
    p = {"ids": ids, "firings_since": firings_since}
    try:
        rows = conn.execute(f"""SELECT COALESCE(root_run_id, run_id)::text, kind, action, COUNT(*), COALESCE(SUM(usd), 0)
            FROM ({gs._alias('run_id = ANY(%(ids)s::uuid[])')}) e GROUP BY 1, 2, 3""", p).fetchall()
    except psycopg.errors.UndefinedTable:  # a database from before the rule engine: cc_guard_events alone
        conn.rollback()
        rows = conn.execute(f"""SELECT {ROOT}::text, g.kind, g.action, COUNT(*), COALESCE(SUM(g.usd), 0)
            FROM cc_guard_events g JOIN cc_runs r ON r.run_id = g.run_id WHERE g.run_id = ANY({IDS}) GROUP BY 1, 2, 3""",
                            {"ids": ids}).fetchall()
    by_kind: dict = {}
    per_run: dict = {}
    for root, kind, action, n, usd in rows:
        kind = gs.event_kind(str(kind))
        e = by_kind.setdefault((kind, action), {"kind": kind, "action": action, "events": 0, "usd": 0.0,
                                                "usd_label": usd_label(kind)})
        e["events"] += int(n)
        e["usd"] = round(e["usd"] + _num(usd), 6)
        per_run[root] = per_run.get(root, 0) + int(n)
    return {"total": sum(per_run.values()), "by_kind": sorted(by_kind.values(), key=lambda e: (-e["events"], e["kind"])),
            "per_run": per_run}


def tool_decisions(conn, ids: list) -> dict:
    """Tool-call outcomes recorded with a run id (cc_tool_decisions), by outcome and per root run."""
    rows = conn.execute(f"""SELECT {ROOT}::text, d.outcome, COUNT(*) FROM cc_tool_decisions d
        JOIN cc_runs r ON r.run_id = d.run_id WHERE d.run_id = ANY({IDS}) GROUP BY 1, 2""", {"ids": ids}).fetchall()
    by: dict = {}
    per_run: dict = {}
    for root, outcome, n in rows:
        by[outcome] = by.get(outcome, 0) + int(n)
        per_run[root] = per_run.get(root, 0) + int(n)
    return {"total": sum(by.values()), "by_outcome": [{"outcome": k, "decisions": v} for k, v in
                                                      sorted(by.items(), key=lambda kv: (-kv[1], kv[0]))],
            "per_run": per_run}


def telemetry(conn, ids: list) -> dict:
    """What the compression packets of these runs found: packets with a run id, personal data / secret detections,
    blocked packets, mean quality score, per root run (cc_telemetry.run_id)."""
    rows = conn.execute(f"""SELECT {ROOT}::text, COUNT(*), COALESCE(SUM(t.pii_count), 0), COALESCE(SUM(t.secrets_count), 0),
        COUNT(*) FILTER (WHERE t.blocked), COALESCE(SUM(t.quality_score), 0), COUNT(*) FILTER (WHERE t.pii_count > 0),
        COUNT(*) FILTER (WHERE t.secrets_count > 0), COUNT(*) FILTER (WHERE t.guardrail_triggered)
        FROM cc_telemetry t JOIN cc_runs r ON r.run_id = t.run_id WHERE t.run_id = ANY({IDS}) GROUP BY 1""",
                        {"ids": ids}).fetchall()
    per = {r[0]: {"packets": int(r[1]), "pii": int(r[2]), "secrets": int(r[3]), "blocked": int(r[4])} for r in rows}
    n = sum(int(r[1]) for r in rows)
    return {"packets": n, "pii_detections": sum(int(r[2]) for r in rows), "secret_detections": sum(int(r[3]) for r in rows),
            "pii_packets": sum(int(r[6]) for r in rows), "secret_packets": sum(int(r[7]) for r in rows),
            "blocked_packets": sum(int(r[4]) for r in rows), "guardrail_packets": sum(int(r[8]) for r in rows),
            "avg_quality": round(sum(_num(r[5]) for r in rows) / n, 4) if n else None, "per_run": per}


def scope_summary(conn, ids: list, firings_since=None) -> dict:
    """The recorded per-run figures of a scope, keyed by root run so the caller attaches them to the runs listed."""
    from context_compiler import spend as sp
    cells = spend_by_root(conn, ids)
    return {"spend_total": sp.merge(cells.values()), "spend_by_root": cells, "runs": run_rows(conn, ids),
            "guard": guard_events(conn, ids, firings_since), "decisions": tool_decisions(conn, ids), "telemetry": telemetry(conn, ids)}


def budget_slots(conn, ids: list) -> dict:
    """The Budget page's context slots (agent / source type: raw and compressed tokens, calls) of these runs' packets
    over their whole life, per root run, plus the runs' spans (the per-span timeline picker)."""
    rows = conn.execute(f"""SELECT t.agent_id, t.source_type, COALESCE(SUM(t.input_tokens), 0),
        COALESCE(SUM(t.output_tokens), 0), COUNT(*) FROM cc_telemetry t WHERE t.run_id = ANY({IDS})
        GROUP BY 1, 2 ORDER BY 1, 4 DESC""", {"ids": ids}).fetchall()
    per_run = conn.execute(f"""SELECT {ROOT}::text, COUNT(*), COALESCE(SUM(t.input_tokens), 0),
        COALESCE(SUM(t.output_tokens), 0) FROM cc_telemetry t JOIN cc_runs r ON r.run_id = t.run_id
        WHERE t.run_id = ANY({IDS}) GROUP BY 1""", {"ids": ids}).fetchall()
    spans = conn.execute(f"""SELECT s.span_id::text, s.run_id::text, s.agent_id, s.start_time, s.call_count
        FROM cc_spans s WHERE s.run_id = ANY({IDS}) AND COALESCE(s.kind, 'run') = 'run'
        ORDER BY s.start_time DESC LIMIT {LISTED}""", {"ids": ids}).fetchall()
    return {"slots": rows,
            "per_run": {r[0]: {"packets": int(r[1]), "raw": int(r[2]), "compressed": int(r[3])} for r in per_run},
            "spans": [{"span_id": s[0], "run_id": s[1], "agent_id": s[2],
                       "started_at": s[3].isoformat() if s[3] else None, "calls": int(s[4] or 0)} for s in spans]}


def stored_content(conn, ids: list) -> dict:
    """Stored (protected) content of these runs: cc_content rows reached through the telemetry row of the same packet."""
    base = (f"FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id JOIN cc_runs r ON r.run_id = t.run_id "
            f"WHERE t.run_id = ANY({IDS})")
    counts = conn.execute(f"SELECT {ROOT}::text, c.protection, c.restorable, COUNT(*) {base} GROUP BY 1, 2, 3",
                          {"ids": ids}).fetchall()
    rows = conn.execute(f"""SELECT c.packet_id, c.source_type, c.source_name, c.original_tokens, c.compressed_tokens,
        c.created_at, c.protection, c.restorable, {ROOT}::text {base} ORDER BY c.created_at DESC LIMIT 100""",
                        {"ids": ids}).fetchall()
    packets = conn.execute(f"SELECT c.packet_id::text, {ROOT}::text {base} ORDER BY c.created_at DESC LIMIT {PACKET_CAP}",
                           {"ids": ids}).fetchall()
    return {"counts": counts, "rows": rows, "packets": packets}


def restore_counts(sconn, packet_ids: list) -> dict:
    """Audit rows about these packets, {(packet_id, action): n}. `sconn` is the system connection (the tenant role may
    only insert audit rows); only packet ids the caller already resolved are asked for."""
    if not packet_ids:
        return {}
    rows = sconn.execute("""SELECT resource_id, action, COUNT(*) FROM cc_audit_log
        WHERE resource_id = ANY(%(p)s) AND action IN ('restore_content', 'restore_refused') GROUP BY 1, 2""",
                         {"p": list(packet_ids)}).fetchall()
    return {(r[0], r[1]): int(r[2]) for r in rows}
