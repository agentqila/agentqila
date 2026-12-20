"""Schema versioning decisions and registry (no database): migrations.py over the Rust core's schema plan."""
import json
from pathlib import Path

import pytest

from context_compiler import migrations as m

PKG = Path(m.__file__).resolve().parent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(m.ENV_AUTO, raising=False)


def state(version, checksum=None, applied_by="startup"):
    if version is None:
        return {"version": None, "rows": [], "baseline": None}
    base = {"version": 1, "checksum": checksum or m.baseline_checksum(), "applied_by": applied_by}
    return {"version": version, "rows": [base], "baseline": base}


def test_every_module_with_baseline_ddl_is_a_listed_source():
    found = set()
    for p in PKG.rglob("*"):
        if p.suffix in (".py", ".sql") and "_proxy" not in p.parts and "__pycache__" not in p.parts:
            if "CREATE TABLE IF NOT EXISTS" in p.read_text(encoding="utf-8", errors="ignore"):
                found.add(p.relative_to(PKG).as_posix())
    # migrations.py holds the version table itself; audit_chain.py is the audit log's own DDL (owned elsewhere)
    missing = found - set(m.BASELINE_SOURCES) - {"migrations.py", "audit_chain.py"}
    assert not missing, f"add to migrations.BASELINE_SOURCES: {sorted(missing)}"


def test_the_registry_is_numbered_from_two():
    assert m.code_version() == 1 + len(m.MIGRATIONS)
    assert [x.version for x in m.registry()] == list(range(2, 2 + len(m.MIGRATIONS)))


def test_a_registry_with_a_gap_is_refused(monkeypatch):
    monkeypatch.setattr(m, "MIGRATIONS", (m.Migration(3, "gap", "SELECT 1"),))
    with pytest.raises(m.SchemaVersionError) as e:
        m.code_version()
    assert e.value.action == "bad_registry"


def test_fresh_database_baselines_when_ddl_allowed_and_is_refused_with_the_command_when_not():
    plan = m.decide(state(None), may_ddl=True, explicit=False)
    assert plan["action"] == "baseline" and plan["pending"][0] == 1
    plan = m.decide(state(None), may_ddl=False, explicit=True)
    assert plan["action"] == "refuse_missing"
    assert m.MIGRATE_COMMAND in str(m.refusal(plan))


def test_up_to_date_starts_in_both_modes():
    assert m.decide(state(m.code_version()), may_ddl=True, explicit=False)["action"] == "ok"
    ok = state(m.code_version(), applied_by="migrate")
    assert m.decide(ok, may_ddl=False, explicit=True)["action"] == "ok"


def test_explicit_mode_wants_a_baseline_recorded_by_migrate_with_this_checksum():
    assert m.decide(state(1, applied_by="startup"), may_ddl=False, explicit=True)["action"] in ("refuse_stale", "ok") \
        if m.code_version() == 1 else True
    stale = state(m.code_version(), checksum="sha256:other", applied_by="migrate")
    plan = m.decide(stale, may_ddl=False, explicit=True)
    assert plan["action"] == "refuse_stale" and m.MIGRATE_COMMAND in str(m.refusal(plan))
    assert m.decide(stale, may_ddl=True, explicit=False)["action"] == "baseline"


def test_a_database_newer_than_the_code_is_always_refused():
    for may in (True, False):
        plan = m.decide(state(m.code_version() + 1), may_ddl=may, explicit=not may)
        err = m.refusal(plan)
        assert plan["action"] == "refuse_newer" and "newer" in str(err) and "backup" in str(err)


def test_older_database_applies_pending_or_is_refused(monkeypatch):
    monkeypatch.setattr(m, "MIGRATIONS", (m.Migration(2, "add x", "SELECT 1"), m.Migration(3, "add y", "SELECT 2")))
    plan = m.decide(state(1), may_ddl=True, explicit=False)
    assert (plan["action"], plan["pending"]) == ("migrate", [2, 3])
    plan = m.decide(state(1), may_ddl=False, explicit=True)
    assert plan["action"] == "refuse_stale" and "version 1" in str(m.refusal(plan))


def test_auto_migrate_switch(monkeypatch):
    assert m.auto_migrate({}) and m.ddl_enabled()
    for v in ("0", "false", "off", "no"):
        assert not m.auto_migrate({m.ENV_AUTO: v})
    monkeypatch.setenv(m.ENV_AUTO, "0")
    assert not m.ddl_enabled()
    with m.forcing_ddl():
        assert m.ddl_enabled()
    assert not m.ddl_enabled()


def test_checksums_are_stable_text_digests():
    assert m.baseline_checksum() == m.baseline_checksum() and m.baseline_checksum().startswith("sha256:")
    assert m.Migration(2, "d", "A\r\nB").checksum == m.Migration(2, "d", "A\nB").checksum


def test_the_plan_is_json_in_json_out_from_the_core():
    from context_compiler import _core
    out = json.loads(_core.scale_schema_plan(json.dumps(
        {"db_version": None, "code_version": 1, "auto_migrate": False})))
    assert out["action"] == "refuse_missing"
    with pytest.raises(ValueError):
        _core.scale_schema_plan(json.dumps({"db_version": 0, "code_version": 1, "auto_migrate": True}))
    assert _core.scale_schema_registry_ok([2, 3]) and not _core.scale_schema_registry_ok([3])
