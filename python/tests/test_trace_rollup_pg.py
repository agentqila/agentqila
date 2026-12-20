"""C4: the hourly trace rollup. Exactness against the direct queries on seeded data across hour boundaries and late
rows, the refresh job (idempotent, one replica at a time, late rows re-rolled), the backfill chunks, and the tenant
role's access (platform tables: none)."""
from __future__ import annotations

import json
import random
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytest.importorskip("fastapi")
from context_compiler.dashboard import rollup  # noqa: E402
from context_compiler.dashboard import series as ser  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

HOUR = timedelta(hours=1)
COMPS = ["provider_policy", "compression", "response_scan", "forward", "usage_record", "guard"]


def _schema(dsn):
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1)._pool.close()  # applies schema.sql (the rollup block included)


def _floor(dt):
    return dt.replace(minute=0, second=0, microsecond=0)


def _seed(conn, now, hours=60, per_hour=9, seed=7):
    """Requests over the last `hours` hours (the newest ending 5 minutes ago), plus requests whose steps straddle an
    hour boundary and a request with a hole. Returns the straddling request ids."""
    rnd = random.Random(seed)
    run = str(uuid.uuid4())
    rows = []

    def step(rid, ts, seq, comp, act, **kw):
        detail = kw.pop("detail", {})
        rows.append((ts, rid, seq, comp, act, kw.get("decision", ""), kw.get("tb", 0), kw.get("ta", 0),
                     json.dumps(detail), kw.get("agent", "agent-a"), run if kw.get("run", True) else None))

    def make(rid, t0, i, spread=0.3):
        n = 3 + i % 4
        t = t0
        for seq in range(n):
            comp = COMPS[(seq + i) % len(COMPS)]
            act = ["applied", "skipped", "passed", "warned", "error", "blocked"][(seq * 3 + i) % 6]
            detail = {}
            if comp == "provider_policy" and i % 2:
                detail["stages"] = {"cache_guard": {"state": "on" if i % 3 else None, "note": f"kept {i % 7} blocks"}}
            if comp == "forward":
                detail["status"] = str([200, 200, 429, 500, 404][i % 5])
                detail["timing"] = {"cc_pre_ms": 2 + (i % 17) * 1.7, "upstream_ttfb_ms": 80 + (i % 29) * 13.3}
            if comp == "compression" and i % 3 == 0:
                detail["compression_tokens_saved"] = 100 + i
                detail["compression_usd_saved"] = 0.001 * (i + 1)
            step(rid, t, seq, comp, act, decision=f"did {i % 5} thing of {i}" if i % 2 else "", tb=1000 + i, ta=600 + i,
                 agent=f"agent-{i % 3}", detail=detail, run=bool(i % 4))
            t = t + timedelta(seconds=spread)

    i = 0
    for h in range(hours, 0, -1):
        base = _floor(now) - timedelta(hours=h)
        for k in range(per_hour):
            make(str(uuid.uuid4()), base + timedelta(minutes=rnd.randint(0, 58), seconds=rnd.randint(0, 59)), i)
            i += 1
    # the newest requests: some in the open hour, ending a few minutes ago
    for k in range(6):
        make(str(uuid.uuid4()), now - timedelta(minutes=5 + 7 * k), i)
        i += 1
    straddle = []
    for h in (1, 2, 5, 30):
        rid = str(uuid.uuid4())
        edge = _floor(now) - timedelta(hours=h)
        make(rid, edge - timedelta(seconds=1), i, spread=1.0)  # first step in hour h+1, later steps in hour h
        straddle.append(rid)
        i += 1
    hole = str(uuid.uuid4())  # first step long before, last step after a gap of three hours
    t0 = _floor(now) - timedelta(hours=10, minutes=-20)
    step(hole, t0, 0, "provider_policy", "applied", decision="a")
    step(hole, t0 + timedelta(hours=3), 1, "forward", "passed", detail={"status": "200"})
    for r in rows:
        conn.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, decision, tokens_before,"
                     " tokens_after, detail, agent_id, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", r)
    conn.commit()
    return straddle


def _canon_overview(parts):
    return {
        "requests": parts["requests"], "errors": parts["errors"], "unattributed": parts["unattributed"],
        "components": sorted(({**c, "usd": round(c["usd"], 6)} for c in parts["components"]), key=lambda c: c["component"]),
        "actions": sorted((c, a, int(n)) for c, a, n in parts["actions"]),
        "decisions": sorted(json.dumps(d, sort_keys=True) for d in parts["decisions"]),
        "substages": sorted((k, str(s), int(n), re.sub(r"[0-9]+", "#", n_ or "")) for k, s, n, n_ in parts["substages"]),
    }


def _direct_overview(db, since):
    with db._pool.connection() as conn:
        total, errs, traced = conn.execute(srv.OVERVIEW_REQUEST_COUNTS_SQL, {"since": since}).fetchone()
    g = db.query_trace_graph(since, detail=False, requests=total)
    return {"requests": int(total), "errors": int(errs), "unattributed": int(traced), "components": g["components"],
            "actions": [(a["component"], a["action"], a["requests"]) for a in g["actions"]],
            "decisions": g["decisions"], "substages": g["substages"]}


def _setup(dsn, now, **kw):
    import psycopg
    _schema(dsn)
    db = srv._DashboardDB(dsn)
    with db._pool.connection() as conn:
        straddle = _seed(conn, now, **kw)
    return db, straddle


def _roll_everything(dsn, now):
    import psycopg
    with psycopg.connect(dsn) as conn:
        return rollup.backfill(conn, chunk_hours=6, now=now)


@requires_postgres
def test_overview_parts_equal_the_direct_queries_across_hour_boundaries():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, _ = _setup(dsn, now)
        out = _roll_everything(dsn, now)
        assert out["hours"] > 50
        for hours, extra in ((24, 30), (30, 0), (48, 17), (55, 3)):
            since = now - timedelta(hours=hours, minutes=extra, seconds=11)
            with db.rollup_connection() as conn:
                parts = rollup.overview_parts(conn, since, now)
            assert parts is not None, hours
            assert _canon_overview(parts) == _canon_overview(_direct_overview(db, since)), hours
            assert parts["as_of"].endswith("Z")
        # an hour-aligned window start has no live head
        since = _floor(now) - timedelta(hours=20)
        with db.rollup_connection() as conn:
            parts = rollup.overview_parts(conn, since, now)
        assert _canon_overview(parts) == _canon_overview(_direct_overview(db, since))


@requires_postgres
def test_a_window_the_rollup_does_not_reach_is_read_live():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, _ = _setup(dsn, now, hours=12)
        import psycopg
        with psycopg.connect(dsn) as conn:
            rollup.refresh_once(conn, now)  # only the last hours: no backfill
        with db.rollup_connection() as conn:
            assert rollup.overview_parts(conn, now - timedelta(hours=10), now) is None  # head far before covered_from
            assert rollup.overview_parts(conn, now - timedelta(minutes=20), now) is None  # inside the open hour
        # and the Overview itself is unchanged: no as_of key, the direct statements ran
        o = db.query_overview(now - timedelta(hours=10))
        assert "as_of" not in o and o["graph"]["requests"] > 0


@requires_postgres
def test_series_rows_equal_the_direct_queries():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, _ = _setup(dsn, now)
        _roll_everything(dsn, now)
        src = rollup.Src(db.rollup_connection)
        for rng in ("24h", "7d"):
            hours, unit = ser.RANGES[rng]
            for metric in ("errors", "tokens_saved"):
                a = ser.series(db._pool, metric, rng)
                b = ser.series(db._pool, metric, rng, src=src)
                assert a["points"] == b["points"] or _close(a["points"], b["points"]), (metric, rng)
            ra, rb = ser.reliability(db._pool, rng), ser.reliability(db._pool, rng, src=src)
            ta, tb = ra.pop("timing"), rb.pop("timing")
            assert rb.pop("as_of").endswith("Z")
            assert ra == rb, rng
            assert ta["requests"] == tb["requests"] and tb["approximate"] is True
            for k in ("cc_pre_p50_ms", "cc_pre_p95_ms", "upstream_p50_ms", "upstream_p95_ms"):
                assert abs(ta[k] - tb[k]) <= 0.06 * ta[k] + 0.2, (k, ta[k], tb[k])
            ba, bb = ser.compression_by_agent(db._pool, rng), ser.compression_by_agent(db._pool, rng, src=src)
            assert _by_agent(ba) == _by_agent(bb), rng


def _by_agent(x):
    return sorted((r["agent_id"], r["requests"], r["tokens_saved"], round(r["usd_saved"], 5)) for r in x["by_agent"])


def _close(a, b):
    if len(a) != len(b):
        return False
    return all(x["t"] == y["t"] and x.get("requests") == y.get("requests") and x.get("value") == y.get("value")
               and abs(float(x.get("usd", 0)) - float(y.get("usd", 0))) < 1e-5 for x, y in zip(a, b))


@requires_postgres
def test_late_rows_are_rolled_again_and_refresh_is_idempotent():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, straddle = _setup(dsn, now)
        _roll_everything(dsn, now)
        import psycopg
        # a late step for a request that started in the last closed hour
        with db._pool.connection() as conn:
            rid = conn.execute("SELECT request_id FROM cc_trace_steps WHERE created_at >= %s AND created_at < %s "
                               "ORDER BY created_at LIMIT 1", (_floor(now) - HOUR, _floor(now))).fetchone()[0]
            conn.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, decision, detail)"
                         " VALUES (%s, %s, 99, 'guard', 'blocked', 'late block', '{}')", (now - timedelta(minutes=1), rid))
            conn.commit()
        since = now - timedelta(hours=24, minutes=5)
        with db.rollup_connection() as conn:
            before = rollup.overview_parts(conn, since, now)
        with psycopg.connect(dsn) as conn:
            rollup.refresh_once(conn, now)  # re-rolls the last three closed hours
        with db.rollup_connection() as conn:
            after = rollup.overview_parts(conn, since, now)
        assert _canon_overview(after) == _canon_overview(_direct_overview(db, since))
        assert _canon_overview(before) != _canon_overview(after)  # the rollup was behind by the late step
        snap = lambda: _dump(dsn)  # noqa: E731
        first = snap()
        with psycopg.connect(dsn) as conn:
            rollup.refresh_once(conn, now)
            rollup.refresh_once(conn, now)
        assert snap() == first  # idempotent: same rows, no duplicates


def _dump(dsn):
    import psycopg
    out = {}
    with psycopg.connect(dsn) as conn:
        for t in rollup.TABLES:
            out[t] = sorted(map(str, conn.execute(f"SELECT * FROM cc_trace_rollup_{t}").fetchall()))
    return out


@requires_postgres
def test_only_one_replica_refreshes_at_a_time():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        _setup(dsn, now, hours=6)
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as holder, psycopg.connect(dsn) as other:
            assert holder.execute("SELECT pg_try_advisory_lock(%s)", (rollup.LOCK_KEY,)).fetchone()[0]
            assert rollup.refresh_once(other, now) == {"skipped": True, "hours": 0}
            assert rollup.backfill(other, now=now)["skipped"] is True
            assert read_count(dsn) == 0  # nothing was written
            holder.execute("SELECT pg_advisory_unlock(%s)", (rollup.LOCK_KEY,))
        with psycopg.connect(dsn) as conn:
            assert rollup.refresh_once(conn, now)["hours"] > 0


def read_count(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT COUNT(*) FROM cc_trace_rollup_requests").fetchone()[0]


@requires_postgres
def test_backfill_runs_in_chunks_newest_first_and_never_writes_the_source():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, _ = _setup(dsn, now, hours=30)
        import psycopg
        seen = []
        with psycopg.connect(dsn) as conn:
            before = conn.execute("SELECT COUNT(*), MAX(id) FROM cc_trace_steps").fetchone()
            conn.rollback()
            out = rollup.backfill(conn, chunk_hours=4, now=now, progress=seen.append)
            st = rollup.read_state(conn)
            after = conn.execute("SELECT COUNT(*), MAX(id) FROM cc_trace_steps").fetchone()
        assert before == after
        assert len(seen) >= 6 and out["hours"] >= 24  # the refresh at the recent end rolled the rest
        oldest = _floor(min(r for (r,) in _q(dsn, "SELECT MIN(created_at) FROM cc_trace_steps")))
        assert st["covered_from"] == oldest and st["watermark"] == _floor(now)
        # re-running is harmless
        with psycopg.connect(dsn) as conn:
            rollup.backfill(conn, chunk_hours=4, now=now)
        assert read_count(dsn) >= 28


def _q(dsn, sql):
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute(sql).fetchall()


@requires_postgres
def test_statement_timeout_stops_a_chunk_and_leaves_the_rollup_unchanged():
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        _setup(dsn, now, hours=4)
        import psycopg
        with psycopg.connect(dsn) as conn:
            with pytest.raises(psycopg.errors.QueryCanceled):
                rollup.roll_hour(conn, _floor(now) - HOUR, timeout_ms=1)  # 1 ms: the first statement is cancelled
            conn.rollback()
        assert read_count(dsn) == 0


@requires_postgres
def test_the_tables_are_platform_and_a_tenant_role_cannot_touch_them():
    import psycopg
    from context_compiler import rls
    from test_rls_inventory_pg import apply_all_schemas
    names = [f"cc_trace_rollup_{t}" for t in ("state", *rollup.TABLES)]
    assert all(rls.TENANCY[n] == "platform" for n in names)
    with scratch_dsn("cc_roll") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        rls.ensure_schema(c)
        rls.ensure_roles(c)
        c.execute("INSERT INTO cc_trace_rollup_requests VALUES (now(), 1, 0, 0)")
        with psycopg.connect(dsn) as c:
            c.execute("SELECT set_config('app.workspace_ids', 'ws_default', false)")
            c.execute("SELECT set_config('app.org_ids', 'org_default', false)")
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            for n in names:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(f"SELECT * FROM {n}")
                c.rollback()
                c.execute(f"SET ROLE {rls.TENANT_ROLE}")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(f"DELETE FROM {n}")
                c.rollback()
                c.execute(f"SET ROLE {rls.TENANT_ROLE}")


@requires_postgres
def test_applying_the_schema_twice_changes_nothing():
    import psycopg
    with scratch_dsn("cc_roll") as dsn:
        _schema(dsn)

        def shape():
            with psycopg.connect(dsn) as c:
                cols = c.execute("SELECT table_name, column_name, data_type, is_nullable, column_default FROM "
                                 "information_schema.columns WHERE table_name LIKE 'cc_trace_rollup%' ORDER BY 1, ordinal_position").fetchall()
                idx = c.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename LIKE 'cc_trace_rollup%' ORDER BY 1").fetchall()
                cons = c.execute("SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
                                 "WHERE conrelid::regclass::text LIKE 'cc_trace_rollup%' ORDER BY 1, 2").fetchall()
            return cols, idx, cons
        a = shape()
        assert len(a[0]) > 40
        _schema(dsn)
        with psycopg.connect(dsn) as c:
            rollup.ensure_schema(c)
        assert shape() == a


def test_the_schema_block_is_the_one_the_dashboard_applies():
    from context_compiler.metrics.postgres import SCHEMA_SQL
    assert rollup.schema_block() in SCHEMA_SQL
    for t in rollup.TABLES:
        assert f"cc_trace_rollup_{t}" in rollup.schema_block()


def test_every_rollup_table_has_a_retention_entry():
    from context_compiler.metrics.postgres import RETENTION_TABLES
    have = {t for t, _ in RETENTION_TABLES}
    assert {f"cc_trace_rollup_{t}" for t in rollup.TABLES} <= have


def test_the_rollup_plan_comes_from_the_core():
    now = datetime.now(timezone.utc)
    ms = lambda d: int(d.timestamp() * 1000)  # noqa: E731
    from context_compiler import _core
    p = json.loads(_core.rollup_plan(json.dumps({"since_ms": ms(now - timedelta(days=7)), "now_ms": ms(now),
                                                  "covered_from_ms": ms(now - timedelta(days=30)),
                                                  "watermark_ms": ms(_floor(now))})))
    assert p["mode"] == "rollup" and p["rollup_to_ms"] == ms(_floor(now)) and p["as_of_ms"] == ms(now)


@requires_postgres
def test_stage_dollars_count_applied_steps_only_and_reroll_rewrites_old_hours():
    """A shadow-mode (skipped) step carries usd_saved but saved nothing: the live query and the rollup must both leave
    it out, and `reroll` must fix hours rolled before the rule existed."""
    import psycopg
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, _ = _setup(dsn, now, hours=6, per_hour=2)
        h0 = _floor(now) - 3 * HOUR
        with db._pool.connection() as conn:
            for act, usd in (("applied", 2.0), ("skipped", 5.0)):
                conn.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, decision, detail)"
                             " VALUES (%s, %s, 0, 'stale_truncate', %s, '', %s)",
                             (h0 + timedelta(minutes=7), str(uuid.uuid4()), act, json.dumps({"usd_saved": usd})))
            conn.commit()
        _roll_everything(dsn, now)
        since = now - timedelta(hours=24)
        with db.rollup_connection() as conn:
            parts = rollup.overview_parts(conn, since, now)
        usd = {c["component"]: c["usd"] for c in parts["components"]}
        assert usd["stale_truncate"] == pytest.approx(2.0)
        direct = {c["component"]: c["usd"] for c in _direct_overview(db, since)["components"]}
        assert direct["stale_truncate"] == pytest.approx(2.0)
        # an hour rolled under the old rule is corrected by reroll, and the revision is recorded
        with psycopg.connect(dsn) as conn:
            conn.execute("UPDATE cc_trace_rollup_stage SET usd = 7.0 WHERE component = 'stale_truncate' AND hour = %s", (h0,))
            conn.execute("DELETE FROM cc_trace_rollup_state WHERE name = 'rollup_rev'")  # an install rolled before rev 3
            conn.commit()
            assert rollup.stored_rev(conn) < rollup.ROLLUP_REV
            rollup.reroll(conn, now - timedelta(days=30))
            assert rollup.stored_rev(conn) == rollup.ROLLUP_REV
        with db.rollup_connection() as conn:
            parts = rollup.overview_parts(conn, since, now)
        assert {c["component"]: c["usd"] for c in parts["components"]}["stale_truncate"] == pytest.approx(2.0)


@requires_postgres
def test_per_request_facts_agree_between_rollup_and_steps_and_follow_the_window():
    """Sent / warned / blocked / errors and compression are counted per request in the window: the rollup (plus the
    live tail) equals the direct read of the steps, a guard-blocked request is not sent, a guard warning is not a
    safety warning, and an old request with a late step is not counted in a window it only touches."""
    from context_compiler.dashboard import server as S
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_roll") as dsn:
        db, _ = _setup(dsn, now, hours=30, per_hour=4)
        run = str(uuid.uuid4())
        h = _floor(now) - 4 * HOUR + timedelta(minutes=10)

        def req(comp_act, comp_tokens=None, run_id=run):
            rid = str(uuid.uuid4())
            det = {"compression_tokens_saved": comp_tokens, "compression_usd_saved": comp_tokens / 1000} if comp_tokens else {}
            with db._pool.connection() as conn:
                for seq, (comp, act, d) in enumerate(comp_act + [("compression", "applied", det)]):
                    conn.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, decision, detail, run_id)"
                                 " VALUES (%s, %s, %s, %s, %s, '', %s, %s)",
                                 (h + timedelta(seconds=seq), rid, seq, comp, act, json.dumps(d), run_id))
                conn.commit()
        req([("secret_guard", "warned", {})], 500)            # sent, warned, 500 saved
        req([("runaway_guard", "blocked", {})], 900)           # guard-blocked: not sent, saves nothing
        req([("runaway_guard", "warned", {})])                 # a guard warning is not a safety warning
        req([("pii_vault", "error", {})])                      # a failed stage
        req([("secret_guard", "warned", {})], 100, run_id=None)  # no run: not a run request
        _roll_everything(dsn, now)
        since = now - timedelta(hours=24)
        with db.rollup_connection() as conn:
            parts = rollup.overview_parts(conn, since, now)
        with db._pool.connection() as conn:
            direct = S.overview_facts_direct(conn, since)
        assert parts["facts"] is not None
        assert tuple(parts["facts"][:5]) == tuple(direct[:5]) and parts["facts"][5] == pytest.approx(direct[5])
        # the four crafted requests add exactly these to whatever the seed holds
        with db._pool.connection() as conn:
            only = conn.execute(rollup.facts_sql(where="t.created_at >= %s AND t.run_id = %s::uuid"), (h, run)).fetchone()
        assert tuple(only[:5]) == (3, 1, 0, 1, 500) and only[5] == pytest.approx(0.5)
