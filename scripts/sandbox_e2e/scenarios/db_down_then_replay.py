"""db_down_then_replay (plan H10, D8, Tasks 11-12): Postgres goes away during 20 calls.

All 20 calls relay 200 while the database is down, each in under 5 s (recording never blocks a request);
/__cc_status `recording.outbox_backlog` becomes > 0 (polled up to 45 s: the writer is asynchronous); after the
database is back, within 30 s the run has exactly 20 usage rows (distinct request ids and, when the table stores
it, distinct idem keys), and `outbox_backlog`, `backlog_age_s` and `mandatory_quarantined` are 0. One upstream
attempt per call.

On a proxy without `/__cc_status.recording` the scenario does a 60 s probe (one call with the database down) and is
SKIPPED, instead of spending ~15 minutes on 20 calls that each wait for the pool timeout."""
from . import _hardening as H

NAME = "db_down_then_replay"
DESCRIPTION = "pg down for 20 calls -> all 200 < 5 s, backlog > 0; pg up -> exactly 20 rows in 30 s, backlog 0"
REQUIRES = "hardening Tasks 11-12"
CAPABILITY = "recording"  # the /__cc_status section that task adds
TIMEOUT_S = 900

CALLS = 20
INPUT, OUTPUT = 40801, 7
CALL_BUDGET_S = 5.0
PROBE_S = 60.0


def recording(status):
    rec = (status or {}).get("recording") if isinstance(status, dict) else None
    return rec if isinstance(rec, dict) else {}


def verify_replayed(ck, rows, calls=CALLS):
    """Pure: exactly `calls` usage rows, one per request id (and per idem key when stored), with these tokens."""
    ck.eq(f"exactly {calls} usage rows after the database returned", len(rows), calls)
    ids = [r.get("request_id") for r in rows]
    ck.eq("no duplicates (distinct request ids)", len(set(ids)), len(ids))
    if rows and "idem_key" in rows[0]:
        keys = [r.get("idem_key") for r in rows]
        ck.eq("no duplicates (distinct idem keys)", len(set(keys)), len(keys))
    else:
        ck.skip_check("distinct idem keys", "cc_llm_usage stores no idem_key: distinctness checked on request_id")
    ck.check("every row has this scenario's tokens",
             all((r.get("input_tokens"), r.get("output_tokens")) == (INPUT, OUTPUT) for r in rows),
             [(r.get("input_tokens"), r.get("output_tokens")) for r in rows][:5])


def verify_drained(ck, rec):
    """Pure: the outbox has drained (plan Task 12 field names)."""
    ck.eq("recording.outbox_backlog back to 0", rec.get("outbox_backlog"), 0)
    ck.eq("recording.backlog_age_s back to 0", rec.get("backlog_age_s"), 0)
    ck.eq("recording.mandatory_quarantined is 0", rec.get("mandatory_quarantined"), 0)


def _call(ctx, c, mark):
    import time
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "replayed"}],
                                  "usage": {"input_tokens": INPUT, "output_tokens": OUTPUT}})
    t = time.time()
    r = c.messages([{"role": "user", "content": mark}], stream=True)
    return r.status, time.time() - t


def run(ctx):
    import time
    ctx.proxy_env(H.SHORT_LIMITS)
    c = ctx.claude()
    if "recording" not in ctx.proxy_status():
        ctx.pg_down()
        try:
            done, res = ctx.in_thread(lambda: _call(ctx, c, H.marker(ctx, "probe")), PROBE_S)
        finally:
            ctx.pg_up()
        took = f"{res[1]:.1f} s, status {res[0]}" if done and isinstance(res, tuple) else f"> {PROBE_S:.0f} s"
        ctx.skip(f"needs hardening Task 11/12 (/__cc_status has no recording section); probe call with the "
                 f"database down took {took}")

    lat, statuses, marks = [], [], []
    ctx.pg_down()
    try:
        for i in range(CALLS):
            m = H.marker(ctx, f"db{i}")
            marks.append(m)
            st, took = _call(ctx, c, m)
            statuses.append(st)
            lat.append(round(took, 1))
        ctx.eq(f"all {CALLS} calls relay 200 while the database is down", statuses, [200] * CALLS)
        ctx.check(f"each call answers in < {CALL_BUDGET_S:.0f} s (recording never blocks a request)",
                  max(lat) < CALL_BUDGET_S, f"latencies {lat}")
        deadline, rec = time.time() + 45, {}
        while time.time() < deadline:
            rec = recording(ctx.proxy_status())
            if (rec.get("outbox_backlog") or 0) > 0:
                break
            time.sleep(1.0)
        ctx.check("recording.outbox_backlog > 0 while the database is down (polled 45 s)",
                  (rec.get("outbox_backlog") or 0) > 0, f"recording={rec!r}")
    finally:
        ctx.pg_up()
    extra = [m for m in marks if len(H.attempts(ctx, "messages", m)) != 1]
    ctx.check(f"one upstream attempt for each of the {CALLS} calls", not extra, f"not exactly once: {extra}")

    q = "SELECT * FROM cc_llm_usage WHERE run_id=%s"
    t_up = time.time()
    rows = ctx.wait_rows(q, (c.session_id,), min_rows=CALLS, timeout=30)
    ctx.check(f"{CALLS} rows within 30 s of the database returning", len(rows) >= CALLS,
              f"{len(rows)} row(s) after {time.time() - t_up:.0f} s")
    rec = {}
    while time.time() < t_up + 30:  # the replay has drained when the backlog is 0
        rec = recording(ctx.proxy_status())
        if rec.get("outbox_backlog") == 0 and rec.get("backlog_age_s") == 0:
            break
        time.sleep(1.0)
    verify_drained(ctx, rec)
    verify_replayed(ctx, ctx.sql(q, (c.session_id,)))  # counted after the drain: a duplicate replay shows here
    # The proxy's own pooled writes (trace writer, run rows) resume too, not only the outbox's direct replay:
    # a new session's run row lands within 15 s (the pool reconnects instead of hanging in connect()).
    c2 = ctx.claude()
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "after the outage"}],
                                  "usage": {"input_tokens": 9, "output_tokens": 2}})
    r2 = c2.messages([{"role": "user", "content": H.marker(ctx, "after")}], stream=False)
    ctx.eq("a call after recovery relays 200", r2.status, 200)
    runs = ctx.wait_rows("SELECT * FROM cc_runs WHERE session_id = %s", (c2.session_id,), timeout=15)
    ctx.check("pooled writes resume after recovery: the new session's cc_runs row within 15 s", len(runs) >= 1,
              f"{len(runs)} row(s): the proxy's pool has not reconnected")
    H.recovered(ctx)
