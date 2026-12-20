"""privacy_stage: the works-council mode accessor and the stored-data pseudonym helper (no Postgres needed)."""
import re
import json

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import privacy_stage as ps
from context_compiler import telemetry_rules

KEY = bytes(range(32))
T0 = 1_767_225_600_000  # 2026-01-01T00:00:00Z
DAY = 86_400_000
REC = {"key_id": "k", "public_key": "A" * 43}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ps._reset_for_tests()
    clock = Clock()
    monkeypatch.setattr(ps, "_clock", clock)
    monkeypatch.setattr(ps, "_install_key", lambda: KEY)
    profiles = {}

    def load(conn, workspace):
        v = profiles.get(workspace)
        if isinstance(v, Exception):
            raise v
        return v

    def load_state(conn, workspace):
        v = load(conn, workspace)
        if v is None:
            return "absent", None
        return ("ok", v) if isinstance(v, dict) else ("malformed", None)

    monkeypatch.setattr(telemetry_rules, "load_state", load_state)
    e = type("E", (), {})()
    e.clock, e.profiles = clock, profiles
    yield e
    ps._reset_for_tests()


def prof(mode, **kw):
    return {"version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]), "mode": mode, **kw}


def test_standard_returns_value_unchanged(env):
    assert ps.of(object(), "w").mode == "standard"
    assert ps.person(object(), "w", "alice@example.com", T0) == "alice@example.com"
    assert ps.session(object(), "w", "s-1", T0) == "s-1"
    env.profiles["w"] = prof("record_nothing")
    env.clock.t += 10
    assert ps.person(object(), "w", "alice@example.com", T0) == "alice@example.com"
    assert not ps.pseudonymous(ps.of(object(), "w"))


@pytest.mark.parametrize("mode", ["aggregate_only", "pseudonymised_controlled"])
def test_pseudonymous_modes_return_16_hex_stable_within_epoch(env, mode):
    env.profiles["w"] = prof(mode)
    a = ps.person(object(), "w", "alice@example.com", T0)
    assert re.fullmatch(r"[0-9a-f]{16}", a)
    assert a == ps.person(object(), "w", "alice@example.com", T0 + 10 * DAY)
    assert a != ps.person(object(), "w", "bob@example.com", T0)
    assert ps.pseudonymous(ps.of(object(), "w"))


def test_epoch_rollover_changes_pseudonym(env):
    env.profiles["w"] = prof("aggregate_only")
    assert ps.person(object(), "w", "a", T0) != ps.person(object(), "w", "a", T0 + 40 * DAY)
    env.clock.t += 10
    env.profiles["w"] = prof("aggregate_only", storage_epoch="none")
    assert ps.person(object(), "w", "a", T0) == ps.person(object(), "w", "a", T0 + 400 * DAY)


def test_different_workspaces_differ(env):
    env.profiles["w1"] = prof("aggregate_only")
    env.profiles["w2"] = prof("aggregate_only")
    assert ps.person(object(), "w1", "a", T0) != ps.person(object(), "w2", "a", T0)


def test_no_key_returns_empty_and_counts(env, monkeypatch):
    env.profiles["w"] = prof("aggregate_only")
    monkeypatch.setattr(ps, "_install_key", lambda: None)
    before = ps.status()["pseudonym_failures"]
    assert ps.person(object(), "w", "alice@example.com", T0) == ""
    assert ps.session(object(), "w", "s", T0) == ""
    assert ps.status()["pseudonym_failures"] == before + 2


def test_failed_profile_read_keeps_last_good(env):
    env.profiles["w"] = prof("aggregate_only", min_group_size=7, storage_epoch="daily", retention_days=30)
    p = ps.of(object(), "w")
    assert (p.mode, p.min_group_size, p.storage_epoch, p.retention_days) == ("aggregate_only", 7, "daily", 30)
    env.profiles["w"] = RuntimeError("db down")
    env.clock.t += 60
    assert ps.of(object(), "w") == p
    assert ps.status()["profile_read_failures"] == 1
    # never read before: Standard defaults
    env.profiles["x"] = RuntimeError("db down")
    d = ps.of(object(), "x")
    assert (d.mode, d.min_group_size, d.storage_epoch, d.retention_days, d.recipient) == ("standard", 10, "monthly", 90, None)


def test_cache_ttl_applies(env):
    env.profiles["w"] = prof("standard")
    assert ps.of(object(), "w").mode == "standard"
    env.profiles["w"] = prof("aggregate_only")
    env.clock.t += 4.9
    assert ps.of(object(), "w").mode == "standard"
    env.clock.t += 0.2
    assert ps.of(object(), "w").mode == "aggregate_only"


def test_conn_none_uses_registered_source_then_last_good(env):
    assert ps.of(None, "w").mode == "standard"  # no source: defaults
    ps.set_source(lambda ws: prof("pseudonymised_controlled", recipients=[REC]))
    env.clock.t += 10
    p = ps.of(None, "w")
    assert p.mode == "pseudonymised_controlled" and p.recipient == REC

    def boom(ws):
        raise RuntimeError("x")

    ps.set_source(boom)
    env.clock.t += 10
    assert ps.of(None, "w") == p
    assert ps.status()["profile_read_failures"] == 1


def test_person_and_session_are_domain_separated(env):
    env.profiles["w"] = prof("aggregate_only")
    p, s = ps.person(object(), "w", "same-text", T0), ps.session(object(), "w", "same-text", T0)
    assert p != s and p and s
    assert p == ps.person(object(), "w", "same-text", T0 + DAY)
    assert s == ps.session(object(), "w", "same-text", T0 + DAY)
    env.profiles["w"] = prof("standard")
    env.clock.t += 10
    assert ps.person(object(), "w", "same-text", T0) == ps.session(object(), "w", "same-text", T0) == "same-text"


def test_missing_source_counted_once_per_ttl(env):
    for _ in range(5):
        assert ps.of(None, "w").mode == "standard"
    assert ps.status()["source_missing"] == 1
    assert ps.of(None, "x").mode == "standard"
    assert ps.status()["source_missing"] == 2
    env.clock.t += 6
    ps.of(None, "w")
    assert ps.status()["source_missing"] == 3


@pytest.mark.parametrize("bad", [
    {"mode": "aggregate_only", "storage_epoch": "hourly"},
    {"mode": "wat"},
    {"mode": "standard", "retention_days": 1},
    {"mode": "standard", "retention_days": "90"},
    {"mode": "standard", "recipients": "x"},
    {"garbage": 1, "mode": 5},
    "not a dict",
    ["list"],
])
def test_malformed_profile_is_degraded_pseudonymous(env, bad):
    env.profiles["w"] = bad
    p = ps.of(object(), "w")
    assert p.degraded and p.mode == "pseudonymised_controlled" and p.recipient is None
    assert ps.status()["malformed_profile"] == 1
    assert re.fullmatch(r"[0-9a-f]{16}", ps.person(object(), "w", "alice@example.com", T0))
    env.profiles["w"] = prof("standard")
    env.clock.t += 6
    good = ps.of(object(), "w")
    assert good.mode == "standard" and not good.degraded


def test_read_exception_is_standard_not_degraded(env):
    env.profiles["w"] = RuntimeError("down")
    p = ps.of(object(), "w")
    assert p.mode == "standard" and not p.degraded
    assert ps.status()["profile_read_failures"] == 1 and ps.status()["malformed_profile"] == 0


def test_empty_and_none_values(env):
    assert ps.person(object(), "w", "") == "" and ps.session(object(), "w", None) is None
    env.profiles["w"] = prof("aggregate_only")
    env.clock.t += 6
    assert ps.person(object(), "w", "") == "" and ps.session(object(), "w", None) == ""
    assert ps.status()["pseudonym_failures"] == 0


def test_key_is_cached_and_recovers(env, monkeypatch):
    env.profiles["w"] = prof("aggregate_only")
    calls = []

    def loader():
        calls.append(1)
        return None if len(calls) == 1 else KEY

    monkeypatch.setattr(ps, "_install_key", loader)
    assert ps.person(object(), "w", "a", T0) == ""
    assert ps.person(object(), "w", "a", T0) == ""  # backoff: no second disk read
    assert len(calls) == 1
    env.clock.t += 6
    assert re.fullmatch(r"[0-9a-f]{16}", ps.person(object(), "w", "a", T0))
    for _ in range(5):
        ps.person(object(), "w", "a", T0)
    assert len(calls) == 2
    assert "key" not in " ".join(ps.status())


def test_tables_are_bounded(env):
    for i in range(1000):
        env.profiles[f"w{i}"] = prof("aggregate_only", min_group_size=2 + i % 5)
        assert ps.of(object(), f"w{i}").min_group_size == 2 + i % 5
    assert len(ps._cache) <= ps.MAX_WORKSPACES and len(ps._last_good) <= ps.MAX_WORKSPACES
    env.clock.t += 6
    assert ps.of(object(), "w3").min_group_size == 5


REAL_LOAD_STATE = telemetry_rules.load_state


@pytest.fixture
def pgconn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_privstage") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.commit()
            yield c


def _store(c, ws, raw_json):
    c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) "
              "VALUES (%s, jsonb_build_object('telemetry_schema', %s::jsonb))", (ws, raw_json))
    c.commit()


@requires_postgres
@pytest.mark.parametrize("raw", ['[1, 2]', '"text"', '42', 'null', '"{not json"', 'true'])
def test_stored_non_dict_profiles_degrade_through_the_real_read_path(env, monkeypatch, pgconn, raw):
    monkeypatch.setattr(telemetry_rules, "load_state", REAL_LOAD_STATE)
    _store(pgconn, "w", raw)
    p = ps.of(pgconn, "w")
    assert p.degraded and p.mode == "pseudonymised_controlled"
    assert ps.status()["malformed_profile"] == 1
    assert re.fullmatch(r"[0-9a-f]{16}", ps.person(pgconn, "w", "alice@example.com", T0))


@requires_postgres
def test_absent_and_good_profiles_through_the_real_read_path(env, monkeypatch, pgconn):
    monkeypatch.setattr(telemetry_rules, "load_state", REAL_LOAD_STATE)
    assert ps.of(pgconn, "none").mode == "standard"  # no row at all
    pgconn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('other', '{\"x\": 1}')")
    pgconn.commit()
    d = ps.of(pgconn, "other")  # a row without the telemetry_schema key
    assert d.mode == "standard" and not d.degraded
    _store(pgconn, "good", json.dumps(prof("aggregate_only", min_group_size=5)))
    g = ps.of(pgconn, "good")
    assert g.mode == "aggregate_only" and g.min_group_size == 5 and not g.degraded
    assert ps.status()["malformed_profile"] == 0


@requires_postgres
def test_string_encoded_valid_profile_is_ok(env, monkeypatch, pgconn):
    monkeypatch.setattr(telemetry_rules, "load_state", REAL_LOAD_STATE)
    _store(pgconn, "w", json.dumps(json.dumps(prof("aggregate_only"))))
    assert ps.of(pgconn, "w").mode == "aggregate_only"
