"""The eval schema migration repairs old rows instead of failing (needs CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_runner as er

pytestmark = requires_postgres

OLD_SCORES = ("CREATE TABLE cc_eval_scores (run_id TEXT NOT NULL, item_id TEXT NOT NULL, metric TEXT NOT NULL, score DOUBLE PRECISION, "
              "pass BOOLEAN, unscored BOOLEAN NOT NULL DEFAULT FALSE, unscored_code TEXT, reason TEXT, judge_model TEXT NOT NULL, "
              "judge_provider TEXT NOT NULL, rubric_id TEXT NOT NULL, rubric_version INTEGER NOT NULL, dataset_id TEXT NOT NULL, "
              "dataset_version TEXT NOT NULL, cost_usd DOUBLE PRECISION NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
              "PRIMARY KEY (run_id, item_id, metric), CHECK (NOT unscored OR score IS NULL))")
INSERT = ("INSERT INTO cc_eval_scores (run_id,item_id,metric,score,unscored,judge_model,judge_provider,rubric_id,rubric_version,"
          "dataset_id,dataset_version,cost_usd) VALUES (%s,%s,'m',NULL,false,'j','p','r',1,'d','v',0)")


def test_the_migration_repairs_rows_that_violate_the_new_check_instead_of_failing():
    import psycopg
    with scratch_dsn("cc_evalrepair") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(OLD_SCORES)
            c.execute(INSERT, ("r", "i"))  # allowed by the old check, refused by the new one
            er.ensure_schema(c)
            assert c.execute("SELECT unscored, score FROM cc_eval_scores").fetchone() == (True, None), "repaired, not rejected"
            er.ensure_schema(c)  # idempotent
            with pytest.raises(psycopg.errors.CheckViolation):
                c.execute(INSERT, ("r", "i2"))
