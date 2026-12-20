"""Rule storage (cc_rules DDL), loading, merge order and the one-time migration of guard settings (throwaway Postgres)."""
import json
import os
import time
import uuid

import pytest

from context_compiler import _core
from context_compiler.guard import GuardRequest, Limit, RunawayGuard
from context_compiler.guard_store import (GuardLoader, builtin_ids, load_rules, merge_rules, migrate_settings,
                                          sanitize_rules)
from context_compiler.runs import RUN_TABLES_SQL

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
OPUS = "claude-opus-5-5"


def _user_rule(rid="user.turns", value=2.0):
    return {"id": rid, "name": "Turn watch", "on": "before_request", "scope": "session", "enabled": True,
            "when": {"metric": "session.turns", "op": ">=", "value": value}, "then": [{"action": "warn"}]}


def _pool():
    """connect() for GuardLoader: a fresh psycopg connection per load (a context manager)."""
    import psycopg
    return psycopg.connect(POSTGRES_DSN)


@pytest.fixture
def db():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # applies schema.sql
    conn = psycopg.connect(POSTGRES_DSN)

    def clean():
        conn.rollback()
        conn.execute("DELETE FROM cc_rules")
        conn.execute("DELETE FROM cc_guard_settings")
        conn.execute("DELETE FROM cc_guard_stops")
        conn.commit()
    clean()
    yield conn
    clean()
    conn.close()


def _set(conn, scope, warn, block, enabled=True):
    conn.execute("""INSERT INTO cc_guard_settings (scope, warn, block, enabled) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (scope) DO UPDATE SET warn = EXCLUDED.warn, block = EXCLUDED.block,
                    enabled = EXCLUDED.enabled""", (scope, warn, block, enabled))
    conn.commit()


def _put_rule(conn, rule, builtin=False, by="test"):
    conn.execute("""INSERT INTO cc_rules (id, rule, builtin, updated_by) VALUES (%s, %s::jsonb, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET rule = EXCLUDED.rule""", (rule["id"], json.dumps(rule), builtin, by))
    conn.commit()


def _req(turn, run):
    return GuardRequest(run_id=run, root_run_id=run, turn_seq=turn, conv="c", model=OPUS, body_bytes=100,
                        request_id="q", starts_turn=True)


def _outcome(guard, turn, run):
    d = guard.check(_req(turn, run))
    return sorted((f.key.split(":")[0], f.action) for f in d.findings), d.block is not None


def test_rules_ddl_text_is_additive():
    for t in ("cc_rules", "cc_rule_channels", "cc_rule_firings"):
        assert f"CREATE TABLE IF NOT EXISTS {t}" in RUN_TABLES_SQL
    assert "ADD COLUMN IF NOT EXISTS tags TEXT[]" in RUN_TABLES_SQL
    assert "DROP TABLE" not in RUN_TABLES_SQL and "DROP COLUMN" not in RUN_TABLES_SQL


@requires_postgres
def test_rules_ddl_is_rerunnable_and_complete(db):
    for _ in range(2):
        db.execute(RUN_TABLES_SQL)
        db.commit()

    def cols(t):
        return {r[0] for r in db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (t,)).fetchall()}
    assert {"id", "rule", "version", "builtin", "updated_at", "updated_by"} <= cols("cc_rules")
    assert {"id", "kind", "config", "updated_at"} <= cols("cc_rule_channels")
    assert {"id", "created_at", "rule_id", "rule_version", "run_id", "root_run_id", "request_id", "trigger", "mode",
            "matched", "actions", "outcome"} <= cols("cc_rule_firings")
    assert "tags" in cols("cc_runs")
    idx = {r[0] for r in db.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'cc_rule_firings'").fetchall()}
    assert {"idx_rule_firings_root", "idx_rule_firings_rule"} <= idx


@requires_postgres
def test_migration_carries_custom_settings_over_and_is_idempotent(db):
    _set(db, "session_turns", 2, 4)
    _set(db, "loop", 4, None, enabled=False)
    skipped = {}
    n = migrate_settings(db, skipped)
    assert n == 4 and skipped == {}
    rows = db.execute("SELECT id, rule, builtin, updated_by FROM cc_rules ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["builtin.loop", "builtin.loop.block", "builtin.session_turns",
                                    "builtin.session_turns.block"]
    assert all(r[2] and r[3] == "migration" for r in rows)
    assert {r[0]: r[1] for r in rows}["builtin.loop"]["enabled"] is False
    # idempotent, and the old table is untouched
    assert migrate_settings(db) == 0
    assert db.execute("SELECT COUNT(*) FROM cc_rules").fetchone()[0] == 4
    assert db.execute("SELECT COUNT(*) FROM cc_guard_settings").fetchone()[0] == 2
    # a rule the user later deleted is not put back by a later start
    db.execute("DELETE FROM cc_rules WHERE id = 'builtin.loop.block'")
    db.commit()
    assert migrate_settings(db) == 0


@requires_postgres
def test_migrated_rules_decide_like_the_old_settings(db):
    _set(db, "session_turns", 2, 4)
    _set(db, "no_progress", 3, 5, enabled=False)
    old = RunawayGuard({"session_turns": Limit(2.0, 4.0, True), "no_progress": Limit(3.0, 5.0, False)})
    new = RunawayGuard()
    loader = GuardLoader(new, _pool, boot=time.time())
    assert loader.load_once() is True and loader.rules_error is None
    assert loader.migration["migrated"] == 4
    assert new.settings == old.settings
    for turn in (1, 2, 3, 4, 5):
        assert _outcome(new, turn, f"n{turn}") == _outcome(old, turn, f"o{turn}")
    assert _outcome(new, 4, "n-b")[1] is True  # the block fires


@requires_postgres
def test_migration_skips_a_scope_the_engine_rejects_and_says_why(db, monkeypatch):
    _set(db, "session_turns", 2, 4)
    _set(db, "loop", 5, 3)  # block below warn: not a valid setting
    _set(db, "session_usd", 30, 60)
    real = _core.rules_from_settings

    def picky(text):
        if "session_usd" in text:
            raise ValueError("engine says no")
        return real(text)
    monkeypatch.setattr(_core, "rules_from_settings", picky)
    skipped = {}
    n = migrate_settings(db, skipped)
    assert n == 2 and set(skipped) == {"loop", "session_usd"}
    assert skipped["session_usd"] == "engine says no"
    monkeypatch.undo()
    g = RunawayGuard()
    loader = GuardLoader(g, _pool, boot=time.time())
    assert loader.load_once() is True  # already migrated: nothing more to do
    assert g.settings["session_turns"] == Limit(2.0, 4.0, True)
    assert g.settings["loop"] == RunawayGuard().settings["loop"]  # defaults kept


@requires_postgres
def test_loader_reports_a_skipped_scope_in_status(db):
    _set(db, "loop", 5, 3)
    _set(db, "session_turns", 2, 4)
    loader = GuardLoader(RunawayGuard(), _pool, boot=time.time())
    assert loader.load_once() is True
    st = loader.status()
    assert st["migration"]["migrated"] == 2 and list(st["migration"]["skipped"]) == ["loop"]
    assert st["migration"]["skipped"]["loop"]


@requires_postgres
def test_migration_skipped_when_a_builtin_row_exists(db):
    rules = json.loads(_core.rules_from_settings("{}"))
    _put_rule(db, next(r for r in rules if r["id"] == "builtin.loop"), builtin=True, by="user")
    _set(db, "session_turns", 2, 4)
    assert migrate_settings(db) == 0
    assert db.execute("SELECT COUNT(*) FROM cc_rules").fetchone()[0] == 1


@requires_postgres
def test_loader_merge_order_config_then_db_and_user_rules(db):
    _put_rule(db, _user_rule("user.shared", 7.0))
    _put_rule(db, _user_rule("user.db_only", 3.0))
    cfg = [_user_rule("user.shared", 99.0), _user_rule("user.cfg_only", 5.0)]
    g = RunawayGuard()
    loader = GuardLoader(g, _pool, boot=time.time(), config_rules=cfg)
    assert loader.load_once() is True and loader.rules_error is None
    active = {r["id"]: r for r in g.rules()}
    assert active["user.shared"]["when"]["value"] == 7.0  # DB wins
    assert {"user.cfg_only", "user.db_only"} <= set(active)
    assert "builtin.session_usd" in active
    assert [r["id"] for r in merge_rules(cfg, [_user_rule("user.shared", 7.0)])] == ["user.shared", "user.cfg_only"]


@requires_postgres
def test_invalid_db_rule_keeps_the_previous_set_and_reports(db, caplog):
    _put_rule(db, _user_rule("user.good", 3.0))
    g = RunawayGuard()
    loader = GuardLoader(g, _pool, boot=time.time())
    assert loader.load_once() and loader.rules_error is None
    before = g.rules()
    bad = _user_rule("user.bad", 3.0)
    bad["when"]["metric"] = "no.such.metric"
    _put_rule(db, bad)
    with caplog.at_level("WARNING", logger="context_compiler.guard_store"):
        for _ in range(3):
            loader.load_once()
    assert g.rules() == before and "user.bad" in (loader.rules_error or "")
    assert loader.status()["rules_error"] == loader.rules_error
    assert sum("guard rules problem" in r.getMessage() for r in caplog.records) == 1  # once per distinct error
    db.execute("DELETE FROM cc_rules WHERE id = 'user.bad'")
    db.commit()
    assert loader.load_once() and loader.rules_error is None


@requires_postgres
def test_stored_fake_builtin_id_is_skipped_and_reported(db):
    ghost = _user_rule("builtin.invented", 3.0)
    _put_rule(db, ghost, builtin=True)
    g = RunawayGuard()
    loader = GuardLoader(g, _pool, boot=time.time())
    assert loader.load_once() is True
    assert "builtin.invented" not in {r["id"] for r in g.rules()}
    assert "builtin.invented" in loader.rules_error


def test_sanitize_rules_and_builtin_ids():
    ghost = _user_rule("builtin.invented", 3.0)
    probs = []
    assert sanitize_rules([ghost, _user_rule("ok"), "x", {}], "x", probs) == [_user_rule("ok")] and len(probs) == 3
    assert "builtin.loop" in builtin_ids() and "builtin.stopped" in builtin_ids()
    assert sanitize_rules("nope", "config", probs) == [] and probs[-1] == "config: rules must be a list"


@requires_postgres
def test_row_columns_never_enter_the_rule(db):
    _put_rule(db, _user_rule("user.a"))
    assert load_rules(db) == [_user_rule("user.a")]  # no version/builtin/updated_*


@requires_postgres
def test_stops_still_block_through_the_loader(db):
    run = str(uuid.uuid4())
    db.execute("INSERT INTO cc_guard_stops (run_id) VALUES (%s)", (run,))
    db.commit()
    g = RunawayGuard()
    assert GuardLoader(g, _pool, boot=time.time()).load_once() is True
    assert g.check(_req(1, run)).block is not None


@requires_postgres
def test_pre_boot_bases_survive_a_restart_with_rules_loaded(db):
    root = str(uuid.uuid4())
    boot = time.time()
    try:
        db.execute("INSERT INTO cc_runs (run_id, turns) VALUES (%s, 3)", (root,))
        db.execute("""INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens, cache_write_tokens,
                      cache_write_1h_tokens, output_tokens, run_id, turn_seq, created_at)
                      VALUES ('t', %s, 20000000, 0, 0, 0, 0, %s, 6, to_timestamp(%s))""", (OPUS, root, boot - 600))
        db.commit()
        _put_rule(db, _user_rule("user.x", 99.0))
        restarted = RunawayGuard()  # a new process: nothing in memory
        loader = GuardLoader(restarted, _pool, boot=boot)
        assert loader.load_once() is True
        restarted.check(_req(1, root))  # the root becomes known and needs its base
        assert loader.load_once() is True
        d = restarted.check(_req(2, root))
        assert any("session_usd" in f.key for f in d.findings), [f.key for f in d.findings]  # the earlier $ counts
    finally:
        db.rollback()
        db.execute("DELETE FROM cc_llm_usage WHERE run_id = %s", (root,))
        db.execute("DELETE FROM cc_runs WHERE run_id = %s", (root,))
        db.commit()


@requires_postgres
def test_one_bad_row_does_not_block_the_other_rules_after_a_restart(db):
    _set(db, "session_turns", 2, 4)
    migrate_settings(db)  # the user's custom thresholds, as built-in rows
    _put_rule(db, _user_rule("user.good", 3.0))
    bad = _user_rule("user.bad", 3.0)
    bad["when"]["metric"] = "no.such.metric"
    _put_rule(db, bad)
    fresh = RunawayGuard()  # a restart: the previous set is just the defaults
    loader = GuardLoader(fresh, _pool, boot=time.time())
    assert loader.load_once() is True
    assert "user.bad" in loader.rules_error and "user.good" not in loader.rules_error
    ids = {r["id"] for r in fresh.rules()}
    assert "user.good" in ids and "user.bad" not in ids
    assert fresh.settings["session_turns"] == Limit(2.0, 4.0, True)  # custom thresholds still enforced
    assert _outcome(fresh, 4, "k")[1] is True


@requires_postgres
def test_invalid_builtin_override_falls_back_to_its_default(db):
    rules = {r["id"]: r for r in json.loads(_core.rules_from_settings("{}"))}
    bad = dict(rules["builtin.loop"])
    bad["when"] = {"metric": "no.such.metric", "op": ">=", "value": 3.0}
    _put_rule(db, bad, builtin=True, by="user")
    _put_rule(db, _user_rule("user.good", 3.0))
    g = RunawayGuard()
    loader = GuardLoader(g, _pool, boot=time.time())
    assert loader.load_once() is True
    assert "builtin.loop" in loader.rules_error
    active = {r["id"]: r for r in g.rules()}
    assert active["builtin.loop"]["when"] == rules["builtin.loop"]["when"] and "user.good" in active


@requires_postgres
def test_migration_waits_for_missing_tables_then_runs(db):
    db.execute("ALTER TABLE cc_rules RENAME TO cc_rules_parked")
    db.commit()
    try:
        _set(db, "session_turns", 2, 4)
        assert migrate_settings(db) == -1
        g = RunawayGuard()
        loader = GuardLoader(g, _pool, boot=time.time())
        assert loader.load_once() is True and loader._migrated is False
        assert loader.migration["error"] == "tables missing"
        db.execute("ALTER TABLE cc_rules_parked RENAME TO cc_rules")
        db.commit()
        assert loader.load_once() is True and loader._migrated is True
        assert loader.migration["migrated"] == 2
        assert g.settings["session_turns"] == Limit(2.0, 4.0, True)
    finally:
        db.rollback()
        db.execute("ALTER TABLE IF EXISTS cc_rules_parked RENAME TO cc_rules")
        db.commit()


@requires_postgres
def test_migration_skip_reasons_survive_a_restart(db):
    _set(db, "loop", 5, 3)
    _set(db, "session_turns", 2, 4)
    first = GuardLoader(RunawayGuard(), _pool, boot=time.time())
    first.load_once()
    assert list(first.migration["skipped"]) == ["loop"]
    value = db.execute("SELECT value FROM cc_rule_meta WHERE key = 'migration'").fetchone()[0]
    assert list(value["skipped"]) == ["loop"] and value["done_at"] > 0
    second = GuardLoader(RunawayGuard(), _pool, boot=time.time())  # a restart
    second.load_once()
    assert second.migration["migrated"] == 0 and second.migration["skipped"] == first.migration["skipped"]
    assert second.status()["migration"]["skipped"]["loop"]
    db.execute("DELETE FROM cc_rule_meta")
    db.commit()


@requires_postgres
def test_stops_are_applied_even_when_the_rules_read_fails(db):
    run = str(uuid.uuid4())
    db.execute("INSERT INTO cc_guard_stops (run_id) VALUES (%s)", (run,))
    db.commit()

    class RulesFail:
        def __init__(self):
            self.c = _pool()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.c.close()
            return False

        def execute(self, sql, params=None):
            if "FROM cc_rules" in sql and "updated_by" not in sql:
                raise OSError("rules read failed")
            return self.c.execute(sql, params)

        def rollback(self):
            self.c.rollback()

        def commit(self):
            self.c.commit()
    g = RunawayGuard()
    loader = GuardLoader(g, RulesFail, boot=time.time())
    loader._migrated = True
    assert loader.load_once() is False and loader.last_error == "OSError"
    assert g.check(_req(1, run)).block is not None


@requires_postgres
def test_migration_pending_log_is_not_repeated(db, caplog):
    db.execute("ALTER TABLE cc_rules RENAME TO cc_rules_parked")
    db.commit()
    try:
        loader = GuardLoader(RunawayGuard(), _pool, boot=time.time())
        with caplog.at_level("WARNING", logger="context_compiler.guard_store"):
            for _ in range(3):
                loader.load_once()
        assert sum("migration pending" in r.getMessage() for r in caplog.records) == 1
    finally:
        db.rollback()
        db.execute("ALTER TABLE IF EXISTS cc_rules_parked RENAME TO cc_rules")
        db.commit()
