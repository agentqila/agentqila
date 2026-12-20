"""--fill-agent-names: name subagent runs after their spawning Task call's description (from transcripts)."""
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
UTC = timezone.utc


def _spawn_line(tid, description, subagent_type="general-purpose", name="Task"):
    return json.dumps({"type": "assistant", "timestamp": datetime.now(UTC).isoformat(),
                       "message": {"role": "assistant", "content": [
                           {"type": "text", "text": "spawning"},
                           {"type": "tool_use", "id": tid, "name": name,
                            "input": {"description": description, "subagent_type": subagent_type, "prompt": "p"}}]}})


@pytest.fixture
def db():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    with psycopg.connect(POSTGRES_DSN) as conn:
        yield conn


def _run(conn, session="", parent=None, tool="", name=""):
    rid = str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, session_id, agent_name, started_at,
                    ended_at) VALUES (%s, %s, %s, %s, %s, NOW() - interval '1 hour', NOW() - interval '1 hour')""",
                 (rid, parent, tool, session, name))
    conn.commit()
    return rid


def _row(conn, rid):
    return conn.execute("SELECT agent_name, agent_type FROM cc_runs WHERE run_id = %s", (rid,)).fetchone()


def test_fills_names_from_the_session_and_subagent_transcripts(db, tmp_path):
    from context_compiler.runs_backfill import fill_agent_names
    s = str(uuid.uuid4())
    t1, t2, t3 = ("toolu_" + uuid.uuid4().hex[:12] for _ in range(3))
    proj = tmp_path / "c--repo"
    (proj / s / "subagents").mkdir(parents=True)
    (proj / f"{s}.jsonl").write_text("\n".join([
        "not json", json.dumps({"type": "user", "message": {"content": "hi"}}),
        _spawn_line(t1, "Review the report", "code-reviewer"),
        _spawn_line(t2, "  Fix   tests ", name="Agent"), "x" * 50]) + "\n", "utf-8")
    (proj / s / "subagents" / "agent-a1.jsonl").write_text(_spawn_line(t3, "Nested helper") + "\n", "utf-8")
    root = _run(db, session=s)
    a = _run(db, parent=root, tool=t1)                      # no session on the child: the parent's is used
    b = _run(db, session=s, parent=root, tool=t2)
    c = _run(db, session=s, parent=root, tool=t3)
    named = _run(db, session=s, parent=root, tool=t1, name="kept")
    unknown = _run(db, session=s, parent=root, tool="toolu_missing")
    ids = [root, a, b, c, named, unknown]

    dry = fill_agent_names(db, projects_root=tmp_path, run_ids=ids)
    assert dry["applied"] is False and dry["candidates"] == 4 and dry["names_found"] == 3
    assert _row(db, a) == ("", "")
    stats = fill_agent_names(db, projects_root=tmp_path, run_ids=ids, apply=True)
    assert stats["names_filled"] == 3 and stats["transcripts"] == 2
    assert _row(db, a) == ("Review the report", "code-reviewer")
    assert _row(db, b) == ("Fix tests", "general-purpose")
    assert _row(db, c) == ("Nested helper", "general-purpose")
    assert _row(db, named)[0] == "kept" and _row(db, unknown) == ("", "") and _row(db, root) == ("", "")
    again = fill_agent_names(db, projects_root=tmp_path, run_ids=ids, apply=True)
    assert again["candidates"] == 1 and again["names_filled"] == 0  # idempotent


def test_skips_over_long_lines_and_missing_root(db, tmp_path):
    from context_compiler.runs_backfill import fill_agent_names
    from context_compiler import runs_backfill
    s = str(uuid.uuid4())
    tid = "toolu_" + uuid.uuid4().hex[:12]
    proj = tmp_path / "p"
    proj.mkdir()
    (proj / f"{s}.jsonl").write_text(_spawn_line(tid, "d" * 50) + "\n", "utf-8")
    rid = _run(db, session=s, parent=None, tool=tid)
    old = runs_backfill.LINK_MAX_LINE
    runs_backfill.LINK_MAX_LINE = 100
    try:
        assert fill_agent_names(db, projects_root=tmp_path, run_ids=[rid])["names_found"] == 0
    finally:
        runs_backfill.LINK_MAX_LINE = old
    assert fill_agent_names(db, projects_root=tmp_path / "nope", run_ids=[rid])["names_found"] == 0
    assert fill_agent_names(db, projects_root=tmp_path, run_ids=[rid])["names_found"] == 1
