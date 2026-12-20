"""Tool decisions and Attachments narrowed to a run, a few runs or a session (GET /api/scope/tool-decisions,
/api/scope/attachments): lifetime sums over the scope's runs, subagent runs included, nothing from other runs."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

pytestmark = requires_postgres


@pytest.fixture
def world():
    import psycopg
    from context_compiler import attachments_store, tool_decisions_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_sconp") as dsn:
        ids = {k: str(uuid.uuid4()) for k in ("a", "a_sub", "other")}
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.execute(tool_decisions_store.TOOL_DECISIONS_DDL)
            c.execute(attachments_store.ATTACHMENTS_DDL)
            for key, parent, sess in (("a", None, "sess-1"), ("a_sub", "a", ""), ("other", None, "sess-2")):
                c.execute("INSERT INTO cc_runs (run_id, parent_run_id, session_id, client, title, model, started_at,"
                          " requests) VALUES (%s, %s, %s, 'claude-code', %s, 'm', %s, 1)",
                          (ids[key], ids.get(parent), sess, key, now - timedelta(days=40)))  # older than the 30-day cap
            for key, outcome, tool, n in (("a", "approved", "Bash", 3), ("a_sub", "rejected_user", "Edit", 1),
                                          ("other", "approved", "Bash", 9)):
                for _ in range(n):
                    c.execute("INSERT INTO cc_tool_decisions (created_at, request_id, run_id, tool, outcome) "
                              "VALUES (%s, %s, %s, %s, %s)", (now - timedelta(days=35), str(uuid.uuid4()), ids[key], tool, outcome))
            for key, ev, n in (("a", "inclusion", 2), ("a_sub", "upload", 1), ("other", "inclusion", 5)):
                for _ in range(n):
                    c.execute("INSERT INTO cc_attachment_events (created_at, request_id, run_id, event, block, est_status, "
                              "est_tokens, attachment_id) VALUES (%s, %s, %s, %s, 'user', 'estimated', 10, %s)",
                              (now - timedelta(days=35), str(uuid.uuid4()), ids[key], ev, uuid.uuid4().hex[:20]))
            c.commit()
        app = server.create_app(dsn)
        admin = make_user(app, Role.ADMIN)
        yield local_client(app), auth(admin.token), ids


def test_a_session_sums_its_runs_and_their_subagents_whatever_their_age(world):
    c, h, ids = world
    d = c.get("/api/scope/tool-decisions?session=sess-1", headers=h).json()
    assert d["total"] == 4 and d["by_outcome"] == {"approved": 3, "rejected_user": 1}  # not the 9 of the other session
    a = c.get("/api/scope/attachments?session=sess-1", headers=h).json()
    assert a["inclusions"] == 2 and a["uploads"] == 1


def test_a_run_and_a_selection_narrow_the_same_way(world):
    c, h, ids = world
    assert c.get(f"/api/scope/tool-decisions?run={ids['other']}", headers=h).json()["total"] == 9
    assert c.get(f"/api/scope/tool-decisions?runs={ids['a']},{ids['other']}", headers=h).json()["total"] == 13
    assert c.get(f"/api/scope/attachments?run={ids['other']}", headers=h).json()["inclusions"] == 5


def test_bad_or_missing_scopes_are_refused(world):
    c, h, ids = world
    for route in ("tool-decisions", "attachments"):
        assert c.get(f"/api/scope/{route}", headers=h).status_code == 400
        assert c.get(f"/api/scope/{route}?run=nope", headers=h).status_code == 400
        assert c.get(f"/api/scope/{route}?session=no-such-session", headers=h).status_code == 404
