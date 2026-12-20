"""--link-sessions: link backfilled runs (no session_id) to Claude Code transcripts by token fingerprint."""
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
UTC = timezone.utc


def _iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _assistant(t, cr, cw, out):
    return json.dumps({"type": "assistant", "timestamp": _iso(t),
                       "message": {"role": "assistant", "usage": {"input_tokens": 3, "cache_read_input_tokens": cr,
                                                                  "cache_creation_input_tokens": cw,
                                                                  "output_tokens": out}}})


class World:
    """Temp transcripts + cc_runs/cc_llm_usage rows with unique token tuples (the DB is shared by tests)."""

    def __init__(self, conn, root):
        self.conn, self.root = conn, root
        self.proj = root / "c--repo"
        self.proj.mkdir(parents=True, exist_ok=True)
        self.t0 = datetime.now(UTC) - timedelta(hours=1)
        self.runs = []
        self.base = 2000 + uuid.uuid4().int % 10_000_000 * 100  # unique token tuples per test

    def tok(self, i):
        """Index -> a strong (unique) fingerprint; a tuple is used as given."""
        return tuple(i) if isinstance(i, tuple) else (self.base + i, 1000 + i, 7 + i)

    def transcript(self, session, entries, agent=None, tool_use_id=None):
        if agent is None:
            path = self.proj / f"{session}.jsonl"
        else:
            sub = self.proj / session / "subagents"
            sub.mkdir(parents=True, exist_ok=True)
            path = sub / f"agent-{agent}.jsonl"
            if tool_use_id:
                (sub / f"agent-{agent}.meta.json").write_text(json.dumps({"toolUseId": tool_use_id}), "utf-8")
        lines = [json.dumps({"type": "user", "timestamp": _iso(self.t0)}), "not json"]
        lines += [_assistant(self.t0 + timedelta(seconds=dt), *self.tok(i)) for i, dt in entries]
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def run(self, usage, session_id="", parent=None, tool_use_id="", cost=1.0):
        """usage: [(token index, seconds after t0)]; a usage row each."""
        rid = str(uuid.uuid4())
        self.conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, session_id, cost_usd, requests,
                             started_at, ended_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                          (rid, parent, tool_use_id, session_id, cost, len(usage), self.t0, self.t0))
        for i, dt in usage:
            cr, cw, out = self.tok(i)
            self.conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, run_id, model, input_tokens,
                                 cache_read_tokens, cache_write_tokens, output_tokens)
                                 VALUES (%s, 'link-test', %s, 'claude-opus-5-5', 3, %s, %s, %s)""",
                              (self.t0 + timedelta(seconds=dt + 2), rid, cr, cw, out))
        self.conn.commit()
        self.runs.append(rid)
        return rid

    def row(self, rid):
        r = self.conn.execute("SELECT session_id, parent_run_id::text, tool_use_id FROM cc_runs WHERE run_id = %s",
                              (rid,)).fetchone()
        return r[0], r[1], r[2]

    def link(self, apply=True):
        from context_compiler.runs_backfill import link_sessions
        return link_sessions(self.conn, projects_root=self.root, apply=apply, run_ids=self.runs)


@pytest.fixture
def world(tmp_path):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    with psycopg.connect(POSTGRES_DSN) as conn:
        # link_sessions asks for each run's workspace (the privacy stage keys sessions per workspace), which lives in the
        # catalog schema the dashboard applies; a database the backfill runs against always has it.
        from context_compiler import catalog_store
        catalog_store.ensure_schema(conn)
        conn.commit()
        yield World(conn, tmp_path / "projects")


def test_links_main_subagent_and_side_call_runs_into_one_session(world):
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10), (1, 20), (5, 90)])
    world.transcript(s, [(2, 40), (3, 50)], agent="a1b2", tool_use_id="toolu_SUB")
    main = world.run([(0, 10), (1, 20)])
    sub = world.run([(2, 40), (3, 50)], cost=0.5)
    side = world.run([(5, 90)], cost=0.25)  # a later conversation key of the main agent (side call)
    stats = world.link()
    assert world.row(main) == (s, None, "")
    assert world.row(sub) == (s, main, "toolu_SUB")
    assert world.row(side) == (s, main, "")
    assert (stats["runs_linked"], stats["roots"], stats["children_subagent"], stats["children_session"],
            stats["unmatched"], stats["conflicting"]) == (3, 1, 1, 1, 0, 0)
    # Totals: root's own row unchanged; the run list's family total now includes both children.
    assert world.conn.execute("SELECT cost_usd FROM cc_runs WHERE run_id = %s", (main,)).fetchone()[0] == 1.0
    fam = world.conn.execute("SELECT SUM(cost_usd), COUNT(*) FROM cc_runs WHERE parent_run_id = %s",
                             (main,)).fetchone()
    assert fam == (0.75, 2)


def test_family_total_in_run_list_has_no_double_count(world):
    from context_compiler.dashboard.server import _DashboardDB
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10), (5, 90)])
    main, side = world.run([(0, 10)], cost=2.0), world.run([(5, 90)], cost=0.5)
    world.link()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        runs = {r["run_id"]: r for r in db.query_runs(world.t0 - timedelta(days=1), limit=500)}
    finally:
        db._pool.close()
    assert side not in runs  # no longer a top-level run
    # Costs come from the usage rows (the stored 2.0 / 0.5 are a cache the list does not show): main's own row
    # plus side's row, each counted once.
    from context_compiler.llm_usage import cost_of

    def row_cost(i):
        cr, cw, out = world.tok(i)
        return cost_of("claude-opus-5-5", 3, out, cr, cw)["cost"]
    assert runs[main]["cost_usd"] == pytest.approx(row_cost(0), abs=1e-6)
    assert runs[main]["total_cost_usd"] == pytest.approx(row_cost(0) + row_cost(5), abs=1e-6)
    assert (runs[main]["subagents"], runs[main]["side_calls"]) == (0, 1)


def test_conflicting_and_unmatched_runs_are_skipped(world):
    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    world.transcript(s1, [(0, 10)])
    world.transcript(s2, [(1, 20)])
    both = world.run([(0, 10), (1, 20)])  # rows match two different sessions
    none = world.run([(9, 30)])  # no transcript message with that fingerprint
    far = world.run([(0, 400)])  # right fingerprint, too far in time (>= 180 s)
    stats = world.link()
    for rid in (both, none, far):
        assert world.row(rid) == ("", None, "")
    assert stats["conflicting"] == 1 and stats["unmatched"] == 2 and stats["runs_linked"] == 0


def test_ambiguous_rows_do_not_match(world):
    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    world.transcript(s1, [(0, 10)])
    world.transcript(s2, [(0, 12)])  # same fingerprint in two sessions
    rid = world.run([(0, 10)])
    stats = world.link()
    assert world.row(rid) == ("", None, "") and stats["unmatched"] == 1 and stats["rows_ambiguous"] == 1


def test_session_without_main_match_uses_earliest_run_as_root(world):
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10)], agent="x1", tool_use_id="toolu_X")
    world.transcript(s, [(1, 30)], agent="y1", tool_use_id="toolu_Y")
    a, b = world.run([(0, 10)]), world.run([(1, 30)])
    stats = world.link()
    assert world.row(a) == (s, None, "")  # the root keeps an empty tool_use_id: it is the session's top run
    assert world.row(b) == (s, a, "toolu_Y")
    assert stats["roots"] == 1 and stats["children_subagent"] == 1


def test_never_overwrites_existing_values(world):
    s = str(uuid.uuid4())
    other = str(uuid.uuid4())
    world.transcript(s, [(0, 10), (1, 20)])
    world.transcript(s, [(2, 40)], agent="a1", tool_use_id="toolu_NEW")
    main = world.run([(0, 10)])
    keep_parent = world.run([], session_id="")  # unrelated top-level run, used as an existing parent
    sub = world.run([(2, 40)], parent=keep_parent, tool_use_id="toolu_OLD")
    already = world.run([(1, 20)], session_id=other)  # has a session: not a candidate at all
    world.link()
    assert world.row(sub) == (s, keep_parent, "toolu_OLD")
    assert world.row(already) == (other, None, "")
    assert world.row(main) == (s, None, "")


def test_dry_run_writes_nothing_and_rerun_is_idempotent(world):
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10)])
    world.transcript(s, [(2, 40)], agent="a1", tool_use_id="toolu_SUB")
    main, sub = world.run([(0, 10)]), world.run([(2, 40)])
    dry = world.link(apply=False)
    assert dry["runs_linked"] == 2 and dry["applied"] is False
    assert world.row(main) == ("", None, "") and world.row(sub) == ("", None, "")
    first = world.link()
    assert first["runs_linked"] == 2 and first["applied"] is True
    snapshot = (world.row(main), world.row(sub))
    again = world.link()
    assert again["runs"] == 0 and again["runs_linked"] == 0
    assert (world.row(main), world.row(sub)) == snapshot


def test_new_runs_join_a_session_already_linked(world):
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10), (5, 90)])
    main = world.run([(0, 10)])
    world.link()
    side = world.run([(5, 90)])  # appears later (e.g. a second backfill)
    world.link()
    assert world.row(side) == (s, main, "")


def test_weak_fingerprints_never_link(world):
    s = str(uuid.uuid4())
    out = 900_000 + world.base % 90_000  # unique-ish output, but cache read + write < 1024
    world.transcript(s, [((0, 0, out), 10), ((500, 523, out), 20)])
    zero, weak = world.run([((0, 0, out), 10)]), world.run([((500, 523, out), 20)])
    stats = world.link()
    assert world.row(zero) == ("", None, "") and world.row(weak) == ("", None, "")
    assert stats["unmatched"] == 2 and stats["rows_matched"] == 0


def test_ambiguous_row_links_only_when_it_includes_the_agreed_session(world):
    s1, s2, s3 = (str(uuid.uuid4()) for _ in range(3))
    world.transcript(s1, [(0, 10), (1, 20)])
    world.transcript(s2, [(1, 22), (2, 40)])
    world.transcript(s3, [(2, 42), (3, 50)])
    ok = world.run([(0, 10), (1, 20)])  # unique s1 + ambiguous {s1, s2}: links to s1
    also = world.run([(3, 50), (2, 40)])  # unique s3 + ambiguous {s2, s3}: includes s3, links
    worse = world.run([(0, 12), (2, 41)])  # unique s1 + ambiguous {s2, s3}: excludes s1, conflicting
    stats = world.link()
    assert world.row(ok)[0] == s1 and world.row(also)[0] == s3
    assert world.row(worse) == ("", None, "")
    assert stats["conflicting"] == 1 and stats["rows_ambiguous"] == 3


def test_run_with_children_stays_top_level_and_gets_no_tool_id(world):
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10)])
    world.transcript(s, [(1, 30)], agent="p1", tool_use_id="toolu_P")
    main = world.run([(0, 10)])
    has_kids = world.run([(1, 30)])
    kid = world.run([], session_id="x" + s[1:], parent=has_kids)  # not a candidate (has a session)
    stats = world.link()
    assert world.row(has_kids) == (s, None, "")
    assert world.row(kid)[1] == has_kids
    assert world.row(main) == (s, None, "")
    assert stats["kept_top_level"] == 1 and stats["children_subagent"] == 0


def test_tool_id_only_filled_under_the_session_root(world):
    s = str(uuid.uuid4())
    world.transcript(s, [(0, 10)])
    world.transcript(s, [(2, 40)], agent="a1", tool_use_id="toolu_A")
    world.transcript(s, [(3, 45)], agent="b1", tool_use_id="toolu_B")
    elsewhere = world.run([], session_id="y" + s[1:])
    main = world.run([(0, 10)])
    under_other = world.run([(2, 40)], parent=elsewhere)  # parented to a run that is not the session root
    under_root = world.run([(3, 45)])
    world.link()
    assert world.row(under_other) == (s, elsewhere, "")
    assert world.row(under_root) == (s, main, "toolu_B")


def test_run_list_counts_subagents_and_side_calls_and_uses_the_family_end(world):
    from context_compiler.dashboard.server import _DashboardDB
    old = datetime.now(UTC) - timedelta(days=3)
    root = world.run([], session_id=str(uuid.uuid4()))
    world.conn.execute("UPDATE cc_runs SET started_at = %s, ended_at = %s WHERE run_id = %s",
                       (old, old + timedelta(minutes=5), root))
    sub = world.run([], parent=root, tool_use_id="toolu_S")
    side = world.run([], parent=root)
    recent = datetime.now(UTC) - timedelta(minutes=2)
    world.conn.execute("UPDATE cc_runs SET ended_at = %s WHERE run_id = ANY(%s::uuid[])", (recent, [sub, side]))
    world.conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        since = datetime.now(UTC) - timedelta(hours=1)
        runs = {r["run_id"]: r for r in db.query_runs(since, limit=1000)}
        by_duration = {r["run_id"] for r in db.query_runs(since, limit=1000, sort="duration")}
        one = db.query_run(root)["run"]
        ov = db.query_overview(datetime.now(UTC) - timedelta(days=4))["runs"]
    finally:
        db._pool.close()
    assert root in runs and root in by_duration  # the root ended days ago, its children minutes ago
    r = runs[root]
    assert (r["subagents"], r["side_calls"]) == (1, 1)
    assert datetime.fromisoformat(r["family_ended_at"]) >= recent - timedelta(seconds=1)
    assert (one["subagents"], one["side_calls"]) == (1, 1)
    assert ov["side_calls"] >= 1 and ov["subagents"] >= 1
