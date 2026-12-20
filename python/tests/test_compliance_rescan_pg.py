"""The scheduled compliance rescan (fake clock, scratch Postgres) and the evidence that was manual before: retention, model
data handling and model processing location. Off unless CC_COMPLIANCE_RESCAN=on; Rust decides when a scan is due; one audit row
and one scan row per run; never blocks start-up. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

from context_compiler import compliance_evidence as evidence  # noqa: E402
from context_compiler import compliance_rescan as rescan  # noqa: E402
from context_compiler import compliance_store as store  # noqa: E402
from context_compiler import catalog_store as cstore  # noqa: E402
from context_compiler import instance_settings as iset  # noqa: E402
from context_compiler import telemetry_rules  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402

SYSTEM = ("system", "", "", None)


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    monkeypatch.delenv("CC_COMPLIANCE_RESCAN", raising=False)
    monkeypatch.delenv("CC_COMPLIANCE_RESCAN_INTERVAL_S", raising=False)
    iset.set_snapshot({})
    with scratch_dsn("cc_test_rescan") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            cstore.ensure_schema(conn)
            conn.commit()
        db = server._DashboardDB(dsn)
        try:
            yield SimpleNamespace(dsn=dsn, db=db, psycopg=psycopg)
        finally:
            db._pool.close()
    iset.set_snapshot({})


def enable(w, framework="gdpr", scope=SYSTEM):
    with w.db.compliance_connection() as c:
        store.set_enabled(c, framework, scope, True, "root")
        c.commit()


def q(w, sql, args=()):
    with w.psycopg.connect(w.dsn) as c:
        return c.execute(sql, args).fetchall()


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


def runner(w, clock, **env):
    e = {"CC_COMPLIANCE_RESCAN": "on", "CC_COMPLIANCE_FRAMEWORKS": "on", **env}
    return rescan.RescanRunner(lambda: w.db, clock=clock, environ=e)


def test_off_by_default_and_without_the_feature(world):
    w = world
    enable(w)
    c = Clock(1_800_000_000)
    assert not rescan.enabled({}) and not rescan.enabled({"CC_COMPLIANCE_RESCAN": "yes"}) and rescan.enabled({"CC_COMPLIANCE_RESCAN": "ON"})
    assert runner(w, c, CC_COMPLIANCE_RESCAN="off").tick() == []
    assert runner(w, c, CC_COMPLIANCE_FRAMEWORKS="off").tick() == []
    assert q(w, "SELECT COUNT(*) FROM cc_compliance_scans")[0][0] == 0


def test_scans_when_due_with_a_fake_clock_and_audits_each_run(world):
    w = world
    enable(w)
    enable(w, "soc2")
    c = Clock(1_800_000_000)
    r = runner(w, c)
    first = r.tick()
    assert len(first) == 2, "never scanned: every enabled framework is due"
    rows = q(w, "SELECT framework_id, trigger, scanned_by FROM cc_compliance_scans ORDER BY framework_id")
    assert rows == [("gdpr", "scheduled", "scheduler"), ("soc2", "scheduled", "scheduler")]
    audit = [json.loads(x[0]) for x in q(w, "SELECT detail FROM cc_audit_log WHERE action = 'compliance.scan' AND actor = 'scheduler' ORDER BY id")]
    assert len(audit) == 2 and {a["framework"] for a in audit} == {"gdpr", "soc2"} and all(a["trigger"] == "scheduled" for a in audit)
    assert {a["scan_id"] for a in audit} == set(first)
    c.t += 3600 * 23
    assert r.tick() == [], "daily by default: 23 hours later nothing is due"
    c.t += 3600 * 2
    assert len(r.tick()) == 2, "past a day: due again"
    assert q(w, "SELECT COUNT(*) FROM cc_compliance_scans")[0][0] == 4


def test_interval_is_clamped_to_one_hour_and_disabled_frameworks_are_skipped(world):
    w = world
    enable(w)
    c = Clock(1_800_000_000)
    r = runner(w, c, CC_COMPLIANCE_RESCAN_INTERVAL_S="10")  # below the minimum: one hour
    assert len(r.tick()) == 1
    c.t += 600
    assert r.tick() == []
    c.t += 3000
    assert len(r.tick()) == 1
    with w.db.compliance_connection() as conn:
        store.set_enabled(conn, "gdpr", SYSTEM, False, "root")
        conn.commit()
    c.t += 7200
    assert r.tick() == []
    # a coming framework that was somehow enabled is skipped, not an error
    with w.db.compliance_connection() as conn:
        store.set_enabled(conn, "pci_dss", SYSTEM, True, "root")
        conn.commit()
    assert r.tick() == []


def test_a_failing_scope_does_not_stop_the_others_and_never_raises(world, monkeypatch):
    w = world
    enable(w)
    enable(w, "soc2")
    real = evidence.collect

    def boom(conn, **kw):
        raise RuntimeError("evidence source down")
    monkeypatch.setattr(evidence, "collect", boom)
    c = Clock(1_800_000_000)
    assert runner(w, c).tick() == []
    monkeypatch.setattr(evidence, "collect", real)
    assert len(runner(w, c).tick()) == 2


def test_audit_failure_means_no_scan(world):
    w = world
    enable(w)

    class NoAudit:
        def __getattr__(self, n):
            return getattr(w.db, n)

        def log_audit(self, *a, **k):
            raise RuntimeError("audit sink full")
    r = rescan.RescanRunner(lambda: NoAudit(), clock=Clock(1_800_000_000), environ={"CC_COMPLIANCE_RESCAN": "on", "CC_COMPLIANCE_FRAMEWORKS": "on"})
    assert r.tick() == []
    assert q(w, "SELECT COUNT(*) FROM cc_compliance_scans")[0][0] == 0


def test_start_is_a_background_task_and_stop_is_clean(world):
    w = world

    async def go():
        r = rescan.RescanRunner(lambda: w.db, tick_s=0.01, clock=Clock(1_800_000_000), environ={})
        r.start()
        assert r.running
        await asyncio.sleep(0.05)
        await r.stop()
        assert not r.running
    asyncio.run(go())


def conn_row(w, name, provider, data_class, content="none", region=None, enabled=True):
    settings = json.dumps({"region": region} if region else {})
    with w.psycopg.connect(w.dsn) as c:
        c.execute("INSERT INTO cc_model_connections (connection_id, name, provider, data_class, content_allowed, settings, enabled, scope_kind, scope_id) "
                  "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,'system','')", ("mc_" + name, name, provider, data_class, content, settings, enabled))
        c.commit()


def test_model_and_retention_evidence_is_read_from_what_the_product_knows(world):
    w = world
    with w.db.compliance_connection() as c:
        ev = evidence.collect(c)
        c.rollback()
    assert ev["models.third_party_content"] == "none" and ev["residency.unknown_location_connections"] == 0
    assert ev["retention.days"] == 90, "the default every workspace starts with"
    conn_row(w, "local1", "ollama", "local", "full")  # local: never counts as a third party
    conn_row(w, "bed", "bedrock", "third_party", "redacted", region="eu-west-1")
    conn_row(w, "oa", "openai", "third_party", "full")
    conn_row(w, "off", "anthropic", "third_party", "full", enabled=False)  # disabled: not in force
    with w.db.compliance_connection() as c:
        ev = evidence.collect(c)
        c.rollback()
    assert ev["models.third_party_content"] == "full"
    assert ev["residency.unknown_location_connections"] == 1, "only the enabled third-party connection with no region"
    with w.psycopg.connect(w.dsn) as c:
        c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('w1', %s::jsonb)",
                  (json.dumps({"telemetry_schema": {"version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]),
                                                    "mode": "standard", "retention_days": 30}}),))
        c.commit()
    with w.db.compliance_connection() as c:
        ev = evidence.collect(c)
        ev_ws = evidence.collect(c, workspace_id="w1")
        c.rollback()
    assert ev["retention.days"] == 30 and ev_ws["retention.days"] == 30
    # and the scan reads them: the three controls are no longer manual
    from context_compiler import compliance_core as cc
    scan = cc.scan("gdpr", ev, [], 1)
    st = {x["id"]: x["status"] for x in scan["controls"]}
    assert st["gdpr.art5-1e.retention"] == "compliant"
    assert st["gdpr.art44.model-location"] == "not_compliant"
    assert st["gdpr.art25.model-content"] == "not_compliant"
