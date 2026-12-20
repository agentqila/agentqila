"""Labels on Postgres: stored per workspace, upserted per labeller, feeding calibration (needs CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import contextlib

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_runner as er
from test_eval_calibration import agreeing, label

pytestmark = requires_postgres


@contextlib.contextmanager
def conns():
    import psycopg
    with scratch_dsn("cc_evlab") as dsn:
        with psycopg.connect(dsn, autocommit=True) as boot:
            er.ensure_schema(boot)

        @contextlib.contextmanager
        def conn():
            with psycopg.connect(dsn, autocommit=True) as c:
                yield c
        yield conn


def test_labels_are_scoped_upserted_and_calibrate():
    import psycopg
    with conns() as conn:
        a, b = er.PgStore(conn, workspace_id="ws_a"), er.PgStore(conn, workspace_id="ws_b")
        with conn() as c:  # labels are listed through their run (the run's visibility decides who sees a label): r1 exists
            c.execute("INSERT INTO cc_eval_runs (run_id, workspace_id, dataset_name, dataset_version, dataset_hash) "
                      "VALUES ('r1', 'ws_a', 'd', '1', 'h')")
        for r in agreeing(30):
            a.add_label(r)
        assert len(a.list_labels()) == 30 and b.list_labels() == []
        assert er.calibration(a)["groups"][0]["status"] == "judge_ok" and er.calibration(b)["groups"] == []
        a.add_label(label(0, 0, 1))  # the same labeller changes the label: an upsert, not a second row
        assert len(a.list_labels()) == 30 and [l for l in a.list_labels() if l["item_id"] == "i0"][0]["human_label"] == 1
        with conn() as c:
            with pytest.raises(psycopg.errors.CheckViolation):
                c.execute("INSERT INTO cc_eval_labels (run_id,item_id,metric,rubric_id,rubric_version,judge_model,kind,judge_label,human_label)"
                          " VALUES ('r','i','m','m',1,'j','binary',0,9)")
        with pytest.raises(er.StoreError):
            a.add_label(label(1, 2, 1))


def test_the_blind_queue_and_labels_work_on_postgres():
    from test_eval_labels import make_run
    with conns() as conn:
        store, _ds = make_run(store=er.PgStore(conn, workspace_id="ws_a"), workspace_id="ws_a")
        q = er.review_queue(store, "r1", min_pairs=3, fraction=0.0)["queue"]
        assert {e["item_id"] for e in q[:2]} == {"i02", "i05"} and all("score" not in e and "pass" not in e for e in q)
        assert er.add_label(store, "r1", q[0]["item_id"], q[0]["metric"], 0, "alice") == {"ok": True}
        assert store.list_labels()[0]["judge_label"] == 1
        other = er.PgStore(conn, workspace_id="ws_b")
        with pytest.raises(KeyError):
            er.review_queue(other, "r1")
        with pytest.raises(KeyError):
            er.add_label(other, "r1", "i02", "answer_correctness", 1, "alice")
