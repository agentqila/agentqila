"""Incident store (I-3): the schema block, exactly-once across replicas, the lifecycle through the Rust rules, the
append-only event log, auto-resolve, retention and tenant isolation, against a scratch Postgres database (never ccdb)."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from context_compiler import baseline, incident_store as st
from context_compiler.metrics.postgres import SCHEMA_SQL

core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "baseline_lifecycle"):
    pytest.skip("core built before the incident lifecycle", allow_module_level=True)

H = 3600
NOW = int(time.time())  # resolved_at is the database clock, so "now" is the real one


def anomaly(series="cache_miss_rate", scope="all", start=NOW - 10 * H, hours=1, observed=0.4, base=0.05, z=9.0):
    return {"series": series, "scope": scope, "window_start": start, "window_end": start + hours * H,
            "observed": observed, "baseline": base, "mad": 0.01, "robust_z": z, "index": 1}


def test_schema_sql_has_the_incident_block_after_the_run_tables():
    assert st.INCIDENT_DDL.strip() in SCHEMA_SQL
    assert SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS cc_incidents") > SCHEMA_SQL.index("-- quality-ab:end")
    for line in st.INCIDENT_DDL.strip().splitlines():
        assert line in SCHEMA_SQL


@pytest.fixture()
def db():
    import psycopg
    with scratch_dsn("cc_inc") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(st.INCIDENT_DDL + st.EXPECTATION_DDL)
        yield dsn


def _conn(dsn):
    import psycopg
    return psycopg.connect(dsn)


@requires_postgres
def test_schema_applied_twice_changes_nothing(db):
    if shutil.which("docker") is None:
        pytest.skip("no docker for pg_dump")
    from psycopg.conninfo import conninfo_to_dict
    name = conninfo_to_dict(db)["dbname"]  # a URL or key=value DSN alike
    container = os.environ.get("CC_TEST_PG_CONTAINER", "cc-ci-test-pg")  # the docker container running the test Postgres

    def dump():
        r = subprocess.run(["docker", "exec", container, "sh", "-c",
                            f'pg_dump -U "${{POSTGRES_USER:-postgres}}" -d {name} --schema-only'], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            pytest.skip("pg_dump unavailable")
        return "\n".join(ln for ln in r.stdout.splitlines() if not ln.startswith(("--", "\\restrict", "\\unrestrict")))

    first = dump()
    assert "cc_incidents" in first and "cc_incident_events_append_only" in first
    with _conn(db) as c:
        c.execute(st.INCIDENT_DDL + st.EXPECTATION_DDL)
        c.execute(st.INCIDENT_DDL + st.EXPECTATION_DDL)
    assert dump() == first


@requires_postgres
def test_open_attach_escalate_and_replay_is_idempotent(db):
    c = _conn(db)
    a1 = anomaly(start=NOW - 20 * H)
    n = st.record_anomalies(c, [a1], NOW)
    assert [x["kind"] for x in n] == ["opened"] and n[0]["severity"] == "suspected"
    assert st.record_anomalies(c, [a1], NOW) == []  # the tick replays the same detection every time
    n = st.record_anomalies(c, [anomaly(start=NOW - 17 * H)], NOW)  # within 6 h of the last sighting: same incident
    assert n == []
    n = st.record_anomalies(c, [anomaly(start=NOW - 15 * H)], NOW)  # third anomaly: confirmed, one escalation notice
    assert [x["kind"] for x in n] == ["escalated"] and n[0]["severity"] == "confirmed"
    inc = st.list_incidents(c)
    assert len(inc) == 1 and inc[0]["anomaly_count"] == 3 and inc[0]["severity"] == "confirmed"
    got = st.get_incident(c, inc[0]["id"])
    kinds = [e["kind"] for e in got["events"]]
    assert kinds[0] == "opened" and kinds.count("opened") == 1 and kinds.count("anomaly_added") == 2
    assert kinds.count("severity_changed") == 1
    assert got["what_changed"]["observed"] == 0.4 and got["what_changed"]["baseline_median"] == 0.05
    assert len(st.list_anomalies(c)) == 3
    # later than the 6 h gap: the old one is superseded (closed) and a new one opens
    n = st.record_anomalies(c, [anomaly(start=NOW - 2 * H)], NOW)
    assert [x["kind"] for x in n] == ["opened"]
    by_status = sorted(i["status"] for i in st.list_incidents(c))
    assert by_status == ["open", "resolved"]
    c.close()


@requires_postgres
def test_two_replicas_write_once(db):
    anomalies = [anomaly(start=NOW - 20 * H), anomaly(start=NOW - 18 * H), anomaly(start=NOW - 16 * H)]
    notices: list = []
    errors: list = []
    barrier = threading.Barrier(2)

    def replica():
        try:
            c = _conn(db)
            barrier.wait()
            notices.extend(st.record_anomalies(c, anomalies, NOW))
            c.close()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=replica) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors, errors
    c = _conn(db)
    assert c.execute("SELECT count(*) FROM cc_anomalies").fetchone()[0] == 3
    assert c.execute("SELECT count(*) FROM cc_incidents").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM cc_incident_events WHERE kind = 'opened'").fetchone()[0] == 1
    kinds = sorted(n["kind"] for n in notices)
    assert kinds == ["escalated", "opened"], kinds  # one notice per open and per escalation, across both replicas
    c.close()


@requires_postgres
def test_lifecycle_acknowledge_resolve_reopen_and_refusals(db):
    c = _conn(db)
    st.record_anomalies(c, [anomaly()], NOW)
    iid = st.list_incidents(c)[0]["id"]
    got = st.transition(c, iid, "acknowledged", "ann", "looking")
    assert got["status"] == "acknowledged" and got["acknowledged_by"] == "ann" and got["owner"] == "ann"
    with pytest.raises(st.IncidentError) as e:
        st.transition(c, iid, "open", "ann")
    assert e.value.code == "illegal_transition"
    with pytest.raises(st.IncidentError) as e:
        st.transition(c, 99999, "resolved", "ann")
    assert e.value.code == "not_found"
    got = st.transition(c, iid, "resolved", "bob")
    assert got["status"] == "resolved" and got["resolved_by"] == "bob" and got["auto_resolved"] is False
    kinds = [x["kind"] for x in got["events"]]
    assert kinds[0] == "opened" and kinds[-2:] == ["acknowledged", "resolved"]
    assert [x["actor"] for x in got["events"]][-2:] == ["ann", "bob"]
    with pytest.raises(st.IncidentError):
        st.transition(c, iid, "acknowledged", "ann")  # resolved -> acknowledged is not a legal step
    # a new matching anomaly within 24 h of the resolve reopens the same incident, with a notice
    n = st.record_anomalies(c, [anomaly(start=NOW - 1 * H)], NOW)
    assert [x["kind"] for x in n] == ["reopened"] and n[0]["incident_id"] == iid
    assert st.get_incident(c, iid)["status"] == "open"
    assert len(st.list_incidents(c)) == 1
    s = st.summary(c)
    assert s["open"] == 1 and s["unresolved"] == 1 and s["by_severity"]["suspected"] == 1
    c.close()


@requires_postgres
def test_events_are_append_only_but_retention_may_delete(db):
    c = _conn(db)
    st.record_anomalies(c, [anomaly()], NOW)
    import psycopg
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("UPDATE cc_incident_events SET actor = 'x'")
    c.rollback()
    c.execute("DELETE FROM cc_incident_events")  # the retention job deletes whole rows
    c.rollback()
    c.close()


@requires_postgres
def test_auto_resolve_after_six_buckets_only(db):
    c = _conn(db)
    st.record_anomalies(c, [anomaly()], NOW)
    sig = baseline.signature("cache_miss_rate", "all")
    assert st.auto_resolve(c, sig, in_baseline=5) == []
    assert st.auto_resolve(c, sig, in_baseline=6, new_linked=1) == []
    closed = st.auto_resolve(c, sig, in_baseline=6)
    assert len(closed) == 1
    got = st.get_incident(c, closed[0])
    assert got["status"] == "resolved" and got["auto_resolved"] is True and got["events"][-1]["kind"] == "auto_resolved"
    assert got["events"][-1]["actor"] == "system"
    c.close()


@requires_postgres
def test_links_are_stored_once(db):
    c = _conn(db)
    run = "11111111-1111-1111-1111-111111111111"
    st.record_anomalies(c, [anomaly(start=NOW - 9 * H), anomaly(start=NOW - 8 * H)], NOW, links=lambda a: [run])
    got = st.get_incident(c, st.list_incidents(c)[0]["id"])
    assert got["runs"] == [{"run_id": run, "event_ref": ""}]
    c.close()


@requires_postgres
def test_detections_and_incident_carry_the_run_the_core_picked(db):
    c = _conn(db)
    big, late = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    runs = [{"run_id": big, "cost_usd": 9.0, "at": NOW - 5 * H}, {"run_id": late, "cost_usd": 1.0, "at": NOW - 2 * H}]
    st.record_anomalies(c, [anomaly(series="cost_per_run", scope="cli/coder", start=NOW - 9 * H, observed=9.0, base=1.0)], NOW, links=lambda a: runs)
    st.record_anomalies(c, [anomaly(series="cache_miss_rate", scope="all", start=NOW - 7 * H)], NOW, links=lambda a: runs)
    st.record_anomalies(c, [anomaly(series="guard_blocks", scope="all", start=NOW - 6 * H)], NOW, links=lambda a: [])
    by = {d["series"]: d for d in st.list_anomalies(c)}
    assert by["cost_per_run"]["run_id"] == big  # one expensive run: the costliest
    assert by["cache_miss_rate"]["run_id"] == late  # an aggregate: the most recent contributing run
    assert by["guard_blocks"]["run_id"] is None  # no run: no tag, no error
    inc = {i["series"]: i for i in st.list_incidents(c)}
    assert inc["cost_per_run"]["run_id"] == big and inc["guard_blocks"]["run_id"] is None
    assert st.get_incident(c, inc["cost_per_run"]["id"])["run_id"] == big
    c.close()


@requires_postgres
def test_retention_purges_old_rows_of_the_new_tables(db):
    from context_compiler.metrics.postgres import RETENTION_TABLES, purge_old_rows
    assert {"cc_anomalies", "cc_incidents", "cc_incident_events", "cc_incident_links"} <= {t for t, _ in RETENTION_TABLES}
    c = _conn(db)
    c.execute("""CREATE TABLE IF NOT EXISTS cc_runs (run_id UUID PRIMARY KEY, parent_run_id UUID, ended_at TIMESTAMPTZ)""")
    st.record_anomalies(c, [anomaly(start=NOW - 9 * H)], NOW,
                        links=lambda a: ["22222222-2222-2222-2222-222222222222"])
    c.execute("UPDATE cc_incidents SET last_seen = NOW() - interval '100 days'")
    c.execute("UPDATE cc_anomalies SET created_at = NOW() - interval '100 days'")
    c.execute("UPDATE cc_incident_links SET created_at = NOW() - interval '100 days'")
    c.execute("ALTER TABLE cc_incident_events DISABLE TRIGGER cc_incident_events_append_only")
    c.execute("UPDATE cc_incident_events SET at = NOW() - interval '100 days'")
    c.execute("ALTER TABLE cc_incident_events ENABLE TRIGGER cc_incident_events_append_only")
    c.commit()
    out = purge_old_rows(c, 30)
    assert out["cc_incidents"] == 1 and out["cc_incident_events"] >= 1 and out["cc_anomalies"] == 1 and out["cc_incident_links"] == 1
    assert c.execute("SELECT count(*) FROM cc_incidents").fetchone()[0] == 0
    c.close()


@requires_postgres
def test_tenant_role_sees_only_its_workspace_and_can_acknowledge():
    import psycopg
    from context_compiler import rls
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_inct") as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        apply_all_schemas(admin)
        admin.execute(st.INCIDENT_DDL + st.EXPECTATION_DDL)
        rls.ensure_schema(admin)
        rls.ensure_roles(admin)
        with psycopg.connect(dsn) as c:
            st.record_anomalies(c, [anomaly()], NOW)
            st.record_anomalies(c, [anomaly(series="latency_ms")], NOW, ws="ws_other")
        for scope, want in (("ws_default", 1), ("ws_other", 0), ("", 0)):
            with psycopg.connect(dsn) as c:
                c.execute("SELECT set_config('app.workspace_ids', %s, false)", (scope,))
                c.execute(f"SET ROLE {rls.TENANT_ROLE}")
                assert len(st.list_incidents(c)) == want, scope
                c.rollback()
        with psycopg.connect(dsn) as c:  # a default-workspace tenant acknowledges; the event is written under the role
            c.execute("SELECT set_config('app.workspace_ids', 'ws_default', false)")
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            iid = st.list_incidents(c)[0]["id"]
            assert st.transition(c, iid, "acknowledged", "tenant-user")["status"] == "acknowledged"
        with psycopg.connect(dsn) as c:  # a tenant of another workspace cannot see or change it
            c.execute("SELECT set_config('app.workspace_ids', 'ws_other', false)")
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            with pytest.raises(st.IncidentError) as e:
                st.transition(c, iid, "resolved", "intruder")
            assert e.value.code == "not_found"


@requires_postgres
def test_replicas_creating_the_schema_together_do_not_deadlock():
    import psycopg
    with scratch_dsn("cc_incs") as dsn:
        errors, barrier = [], threading.Barrier(3)

        def go():
            try:
                with psycopg.connect(dsn) as c:
                    barrier.wait()
                    st.ensure_schema(c)
                    c.commit()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=go) for _ in range(3)]
        [t.start() for t in ts]
        [t.join(60) for t in ts]
        assert not errors, errors
        with psycopg.connect(dsn) as c:
            assert c.execute("SELECT to_regclass('cc_incidents')").fetchone()[0] is not None


@requires_postgres
def test_a_database_made_before_run_tags_gains_the_column_and_keeps_its_rows(db):
    """An install upgraded in place: cc_anomalies exists without run_id and already holds a detection. ensure_schema adds the column
    (old rows stay untagged, no error), then new detections and the incident list/detail carry the run."""
    c = _conn(db)
    st.record_anomalies(c, [anomaly(series="guard_blocks", scope="all", start=NOW - 8 * H)], NOW, links=lambda a: [])
    c.commit()
    c.execute("ALTER TABLE cc_anomalies DROP COLUMN run_id")
    c.commit()
    st.ensure_schema(c)
    c.commit()
    assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = 'cc_anomalies' AND column_name = 'run_id'").fetchone()[0] == 1
    assert [d["run_id"] for d in st.list_anomalies(c)] == [None], "the old detection is untagged, not an error"
    run = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    st.record_anomalies(c, [anomaly(series="cost_per_run", scope="cli/coder", start=NOW - 9 * H, observed=9.0, base=1.0)], NOW,
                        links=lambda a: [{"run_id": run, "cost_usd": 9.0, "at": NOW - 5 * H}])
    c.commit()
    inc = {i["series"]: i for i in st.list_incidents(c)}
    assert inc["cost_per_run"]["run_id"] == run and inc["guard_blocks"]["run_id"] is None
    assert st.get_incident(c, inc["cost_per_run"]["id"])["run_id"] == run
    c.close()
