"""Telemetry schema rules store (Task 7): validation through the Rust binding, the JSONB settings row, the audit, the
preview (the same guard as the live path) and the replacement formats. Postgres tests run on a scratch database."""
from __future__ import annotations

import base64
import json
import re

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import _core, telemetry_rules as tr
from context_compiler.telemetry_catalog import FACTS_JSON

KEY = bytes(range(32))
RID = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
AT = 1_794_000_000_000
FLOOR = json.dumps({"level": "debug", "works_council": False, "disabled": False})
PUB = base64.urlsafe_b64encode(bytes(range(1, 33))).decode().rstrip("=")
PREVIEW_KEY = bytes([0x50]) * 32
ARM = "cc-telemetry: panic on the next guard call (tests only)"


def profile(**kw) -> dict:
    p = {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": "standard",
         "fields": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}}}}
    p.update(kw)
    return p


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_trules") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.commit()
            yield c


def audit(conn, ws="ws_a"):
    return conn.execute("SELECT actor, kind, before_digest, after_digest FROM cc_privacy_audit WHERE workspace_id = %s "
                        "ORDER BY id", (ws,)).fetchall()


def test_the_fixture_profile_is_valid():
    assert tr.validate(profile()) == []


@requires_postgres
def test_save_valid_stores_and_loads_and_keeps_other_keys(conn):
    conn.execute("""INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('ws_a', '{"other": 1}')""")
    assert tr.save(conn, "ws_a", profile(), "alice") == []
    conn.commit()
    assert tr.load(conn, "ws_a") == profile()
    assert conn.execute("SELECT settings -> 'other' FROM cc_workspace_settings WHERE workspace_id = 'ws_a'").fetchone()[0] == 1


@requires_postgres
def test_save_invalid_writes_nothing(conn):
    bad = profile(fields={"span:no.such.field": {"action": "redact", "params": {}}})
    errs = tr.save(conn, "ws_a", bad, "alice")
    conn.commit()
    assert errs and "unknown_field" in errs[0]
    assert tr.load(conn, "ws_a") is None
    assert conn.execute("SELECT count(*) FROM cc_workspace_settings").fetchone()[0] == 0
    assert audit(conn) == []
    # an invalid change leaves the stored profile as it was
    assert tr.save(conn, "ws_a", profile(), "alice") == []
    assert tr.save(conn, "ws_a", bad, "alice")
    conn.commit()
    assert tr.load(conn, "ws_a") == profile() and len(audit(conn)) == 1


@requires_postgres
def test_audit_row_only_when_the_profile_changes(conn):
    assert tr.save(conn, "ws_a", profile(), "alice") == []
    assert tr.save(conn, "ws_a", profile(), "bob") == []  # same content: no new row
    changed = profile(fields={"span:cc.run.id": {"action": "redact", "params": {}}})
    assert tr.save(conn, "ws_a", changed, "bob") == []
    conn.commit()
    rows = audit(conn)
    assert [r[0] for r in rows] == ["alice", "bob"]
    assert rows[0][2] == "0" * 64 and rows[0][3] == tr.digest(profile())
    assert rows[1][2] == tr.digest(profile()) and rows[1][3] == tr.digest(changed)
    assert all(r[1] == "telemetry_schema" for r in rows)


@requires_postgres
def test_saves_chain_and_an_unchanged_save_does_not_touch_the_row(conn):
    one = profile()
    two = profile(fields={"span:cc.run.id": {"action": "redact", "params": {}}})
    assert tr.save(conn, "ws_a", one, "alice") == []
    assert tr.save(conn, "ws_a", two, "bob") == []
    conn.commit()
    rows = audit(conn)
    assert rows[1][2] == rows[0][3]
    stamp = conn.execute("SELECT updated_at, updated_by FROM cc_workspace_settings WHERE workspace_id = 'ws_a'").fetchone()
    assert tr.save(conn, "ws_a", two, "carol") == []
    conn.commit()
    assert conn.execute("SELECT updated_at, updated_by FROM cc_workspace_settings WHERE workspace_id = 'ws_a'").fetchone() == stamp
    assert len(audit(conn)) == 2


@requires_postgres
def test_load_unknown_workspace_is_none(conn):
    assert tr.load(conn, "ws_nobody") is None
    conn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('ws_b', '{}')")
    assert tr.load(conn, "ws_b") is None


@requires_postgres
def test_audit_never_holds_key_material_and_a_private_key_is_refused(conn):
    p = profile(recipients=[{"key_id": "k1", "public_key": PUB}])
    assert tr.save(conn, "ws_a", p, "alice") == []
    conn.commit()
    dump = json.dumps([list(map(str, r)) for r in conn.execute("SELECT * FROM cc_privacy_audit").fetchall()])
    assert PUB not in dump and "k1" not in dump
    assert re.fullmatch(r"[0-9a-f]{64}", audit(conn)[0][3])
    # a private key is not a profile field: refused, nothing written, never echoed
    secret = base64.urlsafe_b64encode(bytes(range(100, 132))).decode().rstrip("=")
    for r in ({"key_id": "k1", "public_key": PUB, "private_key": secret}, {"key_id": "k1", "secret": secret}):
        errs = tr.save(conn, "ws_b", profile(recipients=[r]), "alice")
        assert errs and secret not in " ".join(errs)
    conn.commit()
    assert tr.load(conn, "ws_b") is None and audit(conn, "ws_b") == []


def test_preview_equals_the_live_export_for_the_same_sample():
    p = profile(fields={"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}},
                        "span:cc.client": {"action": "redact", "params": {}}})
    attrs = {"cc.run.id": RID, "cc.client": "claude_code", "cc.outcome": "ok"}
    out = tr.preview(p, {"signal": "span", "attrs": attrs, "workspace": "ws_a", "client": "claude_code",
                         "at_ms": AT, "level": "debug"})
    assert "errors" not in out
    g = _core.TelemetryGuard(FACTS_JSON, "debug", PREVIEW_KEY)
    assert json.loads(g.set_profile("ws_a", json.dumps(p), FLOOR)) == []
    live = g.filter_for("span", attrs, "ws_a", "claude_code", None, AT)
    assert out["exported"] == live
    assert "cc.client" not in live and re.fullmatch(r"[0-9a-f]{16}", live["cc.run.id"])
    assert [list(d) for d in g.take_dropped()] == out["dropped"]


def test_preview_of_an_invalid_profile_reports_errors_and_no_export():
    out = tr.preview(profile(fields={"span:nope": {"action": "redact", "params": {}}}),
                     {"signal": "span", "attrs": {"cc.outcome": "ok"}})
    assert out["errors"] and "exported" not in out


def test_floor_wins_for_works_council_and_disabled_hosts():
    p = profile(fields={"span:cc.outcome": {"action": "pass", "params": {}}})
    for floor in ({"level": "debug", "works_council": True, "disabled": False},
                  {"level": "debug", "works_council": False, "disabled": True}):
        g = _core.TelemetryGuard(FACTS_JSON, "debug", KEY)
        assert json.loads(g.set_profile("ws_a", json.dumps(p), json.dumps(floor))) == []
        assert g.filter_for("span", {"cc.outcome": "ok"}, "ws_a", "claude_code", None, AT) == {}


def test_set_profile_refuses_an_invalid_profile_and_keeps_the_old_one():
    g = _core.TelemetryGuard(FACTS_JSON, "debug", KEY)
    assert json.loads(g.set_profile("ws_a", json.dumps(profile()), FLOOR)) == []
    bad = profile(fields={"span:nope": {"action": "redact", "params": {}}})
    errs = json.loads(g.set_profile("ws_a", json.dumps(bad), FLOOR))
    assert errs and set(errs[0]) == {"field", "code"}
    assert re.fullmatch(r"[0-9a-f]{16}", g.filter_for("span", {"cc.run.id": RID}, "ws_a", None, None, AT)["cc.run.id"])
    assert json.loads(g.set_profile("ws_a", "{not json", FLOOR))[0]["code"] == "invalid_profile"


def test_filter_for_without_a_profile_equals_filter():
    g = _core.TelemetryGuard(FACTS_JSON, "debug", KEY)
    attrs = {"cc.run.id": RID, "cc.outcome": "ok", "cc.agent.id": "alice-agent"}
    assert g.filter_for("span", attrs, "ws_none", "claude_code", None, AT) == g.filter("span", attrs)


def test_filter_for_is_panic_shielded_like_filter():
    g = _core.TelemetryGuard(FACTS_JSON, "debug", KEY)
    g._arm_test_panic(ARM)
    assert g.filter_for("span", {"cc.outcome": "ok"}, "ws_a", None, None, AT) == {}
    assert g.dropped_total >= 1


def test_options_and_validate_come_from_rust():
    o = tr.options()
    assert "pseudonymize" in o["actions"] and any(f["key"] == "span:cc.run.id" for f in o["fields"])
    assert json.loads(_core.telemetry_rules_validate("{}", FACTS_JSON))[0]["code"] == "invalid_profile"


def test_replacement_output_formats_are_pinned():
    for epoch in ("none", "daily", "weekly", "monthly", "quarterly"):
        assert re.fullmatch(r"[0-9a-f]{16}", _core.telemetry_pseudonymize("ws_a", epoch, AT, RID, KEY))
    assert (_core.telemetry_pseudonymize("ws_a", "monthly", AT, RID, KEY)
            != _core.telemetry_pseudonymize("ws_b", "monthly", AT, RID, KEY))
    with pytest.raises(ValueError):
        _core.telemetry_pseudonymize("ws_a", "yearly", AT, RID, KEY)
    with pytest.raises(ValueError):
        _core.telemetry_pseudonymize("ws_a", "monthly", AT, RID, KEY[:5])
    p = profile(recipients=[{"key_id": "k1", "public_key": PUB}],
                fields={"span:cc.run.id": {"action": "encrypt", "params": {"recipient": "k1"}}})
    sealed = tr.preview(p, {"signal": "span", "attrs": {"cc.run.id": RID}, "at_ms": AT, "level": "debug"})["exported"]["cc.run.id"]
    assert re.fullmatch(r"enc1:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", sealed) and len(sealed.encode()) <= 512
    q = tr.preview(profile(), {"signal": "span", "attrs": {"cc.run.id": RID}, "at_ms": AT, "level": "debug"})
    assert re.fullmatch(r"[0-9a-f]{16}", q["exported"]["cc.run.id"])
