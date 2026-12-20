"""G2 in the scaling test: the tables a running deployment keeps writing for its own workspaces are digested only over
the isolation world's rows (checks_rows.SCOPED_TO_WORLD). Negative test: a changed row of the world's workspace fails;
churn on another (corpus) workspace's row does not."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

sys.path.insert(0, str(Path(__file__).parent))
pytestmark = requires_postgres


def test_a_changed_row_of_the_worlds_workspace_fails_and_corpus_churn_does_not(monkeypatch):
    import psycopg
    from context_compiler import rls
    from isolation import checks_rows
    monkeypatch.setattr(rls, "tenant_tables", lambda: ["cc_budget_ledger"])
    monkeypatch.setattr(checks_rows, "SCOPED_TO_WORLD", {"cc_budget_ledger": "workspace_id"})
    with scratch_dsn("cc_g2") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("CREATE TABLE cc_budget_ledger (workspace_id text, usd_micros bigint)")
            c.execute("INSERT INTO cc_budget_ledger VALUES ('ws_iso', 1), ('ws_corpus', 1)")
        world = SimpleNamespace(tags={"a": SimpleNamespace(workspace="ws_iso")},
                                connect=lambda **kw: psycopg.connect(dsn, **kw))
        before = checks_rows._digest(world)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("UPDATE cc_budget_ledger SET usd_micros = 2 WHERE workspace_id = 'ws_corpus'")
        assert checks_rows._digest(world) == before          # the deployment's churn on its own workspaces
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("UPDATE cc_budget_ledger SET usd_micros = 9 WHERE workspace_id = 'ws_iso'")
        assert checks_rows._digest(world) != before          # a changed row of the isolation world fails
