"""Expectations ("this is expected"), owners and escalation in the incident store (I-5) on a scratch Postgres database:
the suppress / exceeds decision before an incident opens (through the Rust core), expiry, revoke, scope, recurrence,
security, fail-closed on an older core, exactly-once across replicas, the preview, the review list, owner checks, the
one-time escalation and tenant isolation under the non-superuser role. No live data."""
from __future__ import annotations

import datetime as dt
import shutil
import subprocess
import threading
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import baseline, expectation_store as ex, incident_store as st
from context_compiler.metrics.postgres import SCHEMA_SQL

core = pytest.importorskip("context_compiler._core")
if 3 not in list(getattr(core, "baseline_contract", lambda: [])()):
    pytest.skip("core built before the expectations contract", allow_module_level=True)

H = 3600
D = 86400
NOW = int(time.time())
T0 = (NOW - 2 * D) - (NOW - 2 * D) % H  # an hour boundary two days ago


def an(start=T0, observed=0.4, series="cache_miss_rate", scope="all", **kw):
    return {"series": series, "scope": scope, "window_start": start, "window_end": start + H, "observed": observed,
            "baseline": 0.05, "mad": 0.01, "robust_z": 9.0, "index": 1, **kw}


def _conn(dsn):
    import psycopg
    return psycopg.connect(dsn)


@pytest.fixture()
def db():
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_exp") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            apply_all_schemas(c)
            c.execute("INSERT INTO cc_principals (principal_id, kind, display_name, status) VALUES "
                      "('ana', 'user', 'Ana', 'active'), ('bob', 'user', 'Bob', 'disabled'), "
                      "('grp_ops', 'group', 'Ops', 'active'), ('svc', 'service_principal', 'Svc', 'active') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_group_members (group_id, member_id, added_by) VALUES ('grp_ops', 'ana', 'test')")
        yield dsn


def open_incident(c, **kw):
    n = st.record_anomalies(c, [an(**kw)], NOW)
    assert [x["kind"] for x in n] == ["opened"], n
    return st.list_incidents(c)[0]["id"]


def mark(c, iid, **body):
    return ex.create(c, iid, {"reason": "planned load test", **body}, "admin")


def anomalies(c, where="TRUE"):
    return c.execute(f"SELECT state, suppressed_by, exceeds_by, incident_id FROM cc_anomalies WHERE {where} ORDER BY window_start").fetchall()


# --- schema ------------------------------------------------------------------------------------------------------------

def test_schema_sql_has_the_expectation_block_after_the_incident_block():
    assert st.EXPECTATION_DDL.strip() in SCHEMA_SQL
    assert SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS cc_run_expectations") > SCHEMA_SQL.index("cc_incident_events_append_only")
    assert SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS cc_run_expectations") > SCHEMA_SQL.index("-- quality-ab:end")
    from context_compiler import rls
    assert rls.TENANCY["cc_run_expectations"] == "direct"


@requires_postgres
def test_schema_applied_twice_changes_nothing(db):
    if shutil.which("docker") is None:
        pytest.skip("pg_dump runs inside the docker container cc-ci-test-pg and docker is not installed")
    try:
        up = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", "cc-ci-test-pg"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("docker is not responding, so pg_dump cannot run in cc-ci-test-pg")
    if up.returncode != 0 or up.stdout.strip() != "true":
        pytest.skip("the docker container cc-ci-test-pg is not running (this test never starts containers)")
    from psycopg.conninfo import conninfo_to_dict
    name = conninfo_to_dict(db)["dbname"]  # db is a key=value DSN
    def dump():
        r = subprocess.run(["docker", "exec", "cc-ci-test-pg", "sh", "-c",
                            f'pg_dump -U "${{POSTGRES_USER:-postgres}}" -d {name} --schema-only'], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            pytest.skip(f"pg_dump failed inside cc-ci-test-pg: {r.stderr.strip()[:200]}")
        return "\n".join(ln for ln in r.stdout.splitlines() if not ln.startswith(("--", "\\restrict", "\\unrestrict")))

    first = dump()
    assert "cc_run_expectations" in first and "idx_incident_events_one_escalation" in first and "owner_type" in first
    with _conn(db) as c:
        c.execute(SCHEMA_SQL)
        c.execute(SCHEMA_SQL)
        c.execute(st.INCIDENT_DDL + st.EXPECTATION_DDL)
    assert dump() == first


# --- suppress, exceed, expire, revoke, scope ---------------------------------------------------------------------------

@requires_postgres
def test_inside_the_band_is_stored_suppressed_and_opens_no_incident_and_no_notice(db):
    c = _conn(db)
    iid = open_incident(c)
    e = mark(c, iid)
    assert e["existing"] is False and e["side"] == "above" and abs(e["limit"] - 0.6) < 1e-9  # 1.5 x the largest observed
    assert e["expires_at"] - e["created_at"] == pytest.approx(30 * D, abs=5)  # the 30-day default
    inc = st.get_incident(c, iid)
    assert inc["status"] == "resolved" and [x["kind"] for x in inc["events"]][-2:] == ["marked_expected", "resolved"]
    later = an(start=T0 + 3 * H, observed=0.55)
    assert st.record_anomalies(c, [later], NOW) == []  # no notice
    assert [i["id"] for i in st.list_incidents(c)] == [iid]  # no new incident, the resolved one is not reopened
    assert st.get_incident(c, iid)["status"] == "resolved"
    rows = anomalies(c)
    assert rows[-1][0] == "suppressed" and rows[-1][1] == e["id"] and rows[-1][3] is None  # stored, marked, no incident
    assert st.record_anomalies(c, [later], NOW) == []  # the tick finds it again: nothing changes
    got = ex.list_expectations(c)[0]
    assert got["matched"] == 1 and got["last_matched_at"] is not None and got["suppressed_incidents"] == 1
    assert [a["suppressed_by"] for a in st.list_anomalies(c) if a["state"] == "suppressed"] == [e["id"]]
    c.close()


@requires_postgres
def test_beyond_the_band_opens_an_incident_marked_exceeds_expectation(db):
    c = _conn(db)
    iid = open_incident(c)
    e = mark(c, iid)
    n = st.record_anomalies(c, [an(start=T0 + 3 * H, observed=0.7)], NOW)  # 0.7 > 0.6
    assert [x["kind"] for x in n] == ["opened"]
    new = [i for i in st.list_incidents(c) if i["id"] != iid][0]
    assert new["exceeds_expectation"] is True and new["exceeds_expectation_id"] == e["id"]
    d = st.get_incident(c, new["id"])
    assert "exceeds_expectation" in [x["kind"] for x in d["events"]]
    assert anomalies(c)[-1][2] == e["id"] and anomalies(c)[-1][0] == "attached"
    assert ex.list_expectations(c)[0]["exceeded"] == 1 and ex.list_expectations(c)[0]["matched"] == 0
    c.close()


@requires_postgres
def test_the_other_direction_scope_and_series_are_not_covered(db):
    c = _conn(db)
    mark(c, open_incident(c))
    drop = {**an(start=T0 + 3 * H, observed=0.01), "baseline": 0.5}
    assert [x["kind"] for x in st.record_anomalies(c, [drop], NOW)] == ["opened"]  # a drop: the other direction
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=T0 + 4 * H, observed=0.5, scope="x/y")], NOW)] == ["opened"]
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=T0 + 5 * H, observed=0.5, series="latency_ms")], NOW)] == ["opened"]
    c.close()


@requires_postgres
def test_never_after_expiry_and_never_once_revoked(db):
    c = _conn(db)
    iid = open_incident(c)
    e = mark(c, iid)
    c.execute("UPDATE cc_run_expectations SET expires_at = to_timestamp(%s) WHERE id = %s", (NOW - H, e["id"]))  # lapsed at the tick's own "now"
    c.commit()
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=T0 + 3 * H, observed=0.5)], NOW)] == ["opened"]  # lapsed: opens
    c.execute("UPDATE cc_run_expectations SET expires_at = NOW() + interval '1 day' WHERE id = %s", (e["id"],))
    c.commit()
    r = ex.revoke(c, e["id"], "no longer planned", "admin")
    assert r["revoked_by"] == "admin" and r["revoke_reason"] == "no longer planned" and r["already_revoked"] is False
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=T0 + 30 * H, observed=0.5)], NOW)] == ["opened"]  # revoked: opens
    assert ex.revoke(c, e["id"], "again", "admin")["already_revoked"] is True  # idempotent
    assert ex.list_expectations(c) == []  # not in force
    assert [x["status"] for x in ex.list_expectations(c, include_ended=True)] == ["revoked"]
    c.close()


@requires_postgres
def test_security_detections_are_never_suppressed(db):
    c = _conn(db)
    mark(c, open_incident(c))
    n = st.record_anomalies(c, [an(start=T0 + 3 * H, observed=0.5, security=True)], NOW)
    assert [x["kind"] for x in n] == ["opened"]  # inside the band, but a guard stop of kind security is behind it
    assert st.get_incident(c, st.list_incidents(c)[0]["id"])["status"] == "open"
    c.close()


@requires_postgres
def test_an_older_core_fails_closed_incidents_still_open(db, monkeypatch):
    c = _conn(db)
    mark(c, open_incident(c))

    def refuse(*a, **k):
        raise baseline.BaselineUnavailable("unavailable")
    monkeypatch.setattr(baseline, "expectations", refuse)
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=T0 + 3 * H, observed=0.5)], NOW)] == ["opened"]
    assert anomalies(c)[-1][0] == "attached"  # stored as a normal detection, not suppressed
    c.close()


def test_baseline_requires_contract_three_and_an_older_core_means_unavailable(monkeypatch):
    assert baseline.CONTRACT == 3 and baseline.status() == "available"
    monkeypatch.setattr(core, "baseline_contract", lambda: [1, 2])  # a core built before contract 3
    assert baseline.status() == "unavailable"
    with pytest.raises(baseline.BaselineUnavailable):
        baseline.expectations("review", {"expectations": [], "now": 0})


@requires_postgres
def test_recurrence_window_is_honoured_in_utc(db):
    c = _conn(db)
    iid = open_incident(c)
    dow = dt.datetime.fromtimestamp(T0, dt.timezone.utc).weekday()
    hour = dt.datetime.fromtimestamp(T0, dt.timezone.utc).hour
    mark(c, iid, window={"days": [dow], "start_hour": hour, "end_hour": hour + 1})
    week = T0 + 7 * D
    now = week + 2 * H
    assert st.record_anomalies(c, [an(start=week, observed=0.5)], now) == []  # the same weekday and hour: suppressed
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=week + H, observed=0.5)], now)] == ["opened"]  # an hour later
    assert [x["kind"] for x in st.record_anomalies(c, [an(start=week + D, observed=0.5)], now)] == ["opened"]  # next day
    assert [r[0] for r in anomalies(c)].count("suppressed") == 1
    c.close()


@requires_postgres
def test_replicas_suppressing_the_same_detection_count_it_once(db):
    c = _conn(db)
    mark(c, open_incident(c))
    c.close()
    errors, barrier = [], threading.Barrier(3)

    def replica():
        try:
            with _conn(db) as cc:
                barrier.wait()
                assert st.record_anomalies(cc, [an(start=T0 + 3 * H, observed=0.5)], NOW) == []
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=replica) for _ in range(3)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors, errors
    with _conn(db) as cc:
        assert cc.execute("SELECT count(*) FROM cc_anomalies WHERE state = 'suppressed'").fetchone()[0] == 1
        assert cc.execute("SELECT matched_count FROM cc_run_expectations").fetchone()[0] == 1


# --- create, validate, edit, review -------------------------------------------------------------------------------------

@requires_postgres
def test_create_is_idempotent_and_validated(db):
    c = _conn(db)
    iid = open_incident(c)
    for bad, code in (({"days": 181}, "bad_days"), ({"days": 0}, "bad_days"), ({"cap_factor": 9}, "bad_cap"),
                      ({"reason": "  "}, "reason_required"), ({"window": {"days": [8], "start_hour": 1, "end_hour": 3}}, "bad_window")):
        body = {"reason": "x", **bad}
        with pytest.raises(ex.ExpectationError) as e:
            ex.create(c, iid, body, "admin")
        assert e.value.code == code, (bad, e.value.code)
    assert c.execute("SELECT count(*) FROM cc_run_expectations").fetchone()[0] == 0
    assert st.get_incident(c, iid)["status"] == "open"  # a refused request changed nothing
    first = mark(c, iid, days=180)
    assert first["expires_at"] - first["created_at"] == pytest.approx(180 * D, abs=5)
    second = mark(c, iid)
    assert second["existing"] is True and second["id"] == first["id"]
    assert c.execute("SELECT count(*) FROM cc_run_expectations").fetchone()[0] == 1
    assert [e["kind"] for e in st.get_incident(c, iid)["events"]].count("marked_expected") == 1
    with pytest.raises(ex.ExpectationError) as e:
        ex.create(c, 99999, {"reason": "x"}, "admin")
    assert e.value.code == "incident_not_found"
    c.close()


@requires_postgres
def test_renew_is_bounded_and_needs_a_reason_and_the_review_list_warns_before_expiry(db):
    c = _conn(db)
    e = mark(c, open_incident(c))
    assert ex.list_expectations(c)[0]["needs_review"] is False and ex.list_expectations(c)[0]["days_left"] == 30
    with pytest.raises(ex.ExpectationError) as r:
        ex.renew(c, e["id"], 181, "why", "admin")
    assert r.value.code == "bad_days"
    with pytest.raises(ex.ExpectationError) as r:
        ex.renew(c, e["id"], 10, "", "admin")
    assert r.value.code == "reason_required"
    out = ex.renew(c, e["id"], 5, "load test ends sooner", "admin")
    assert out["edited_by"] == "admin" and out["expires_at"] - time.time() < 6 * D
    row = ex.list_expectations(c)[0]
    assert row["needs_review"] is True and row["days_left"] <= 5 and row["status"] == "in_force"
    c.execute("UPDATE cc_run_expectations SET expires_at = NOW() - interval '1 hour'")
    c.commit()
    assert ex.list_expectations(c) == []
    lapsed = ex.list_expectations(c, include_ended=True)[0]
    assert lapsed["status"] == "lapsed" and lapsed["needs_review"] is True and lapsed["days_left"] == 0
    with pytest.raises(ex.ExpectationError) as r:
        ex.renew(c, 99999, 5, "x", "admin")
    assert r.value.code == "not_found"
    c.close()


# --- preview -----------------------------------------------------------------------------------------------------------

@requires_postgres
def test_preview_says_so_when_it_cannot_be_computed(db):
    c = _conn(db)
    iid = open_incident(c)
    p = ex.preview(c, iid, {"days": 30})
    assert p["computable"] is False and "history" in p["why"] and p["band"]["limit"] == pytest.approx(0.6)
    with pytest.raises(ex.ExpectationError):
        ex.preview(c, iid, {"days": 400})
    c.close()


@requires_postgres
def test_preview_counts_what_the_replay_over_the_stored_history_would_have_suppressed():
    import psycopg
    from context_compiler import anomaly_tick as tick
    from test_anomaly_tick_pg import SEED
    with scratch_dsn("cc_expprev") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c0:
            c0.execute(SCHEMA_SQL)
            c0.execute(SEED, {"lo": 2, "hi": 5})
        c = psycopg.connect(dsn)
        tick.run_once(c, int(time.time()), None, escalate_h=0)
        inc = [i for i in st.list_incidents(c) if i["series"] == "cache_miss_rate"][0]
        p = ex.preview(c, inc["id"], {"days": 30})
        assert p["computable"] is True and p["detections"] >= 1, p
        assert p["incidents"] >= 1 and p["incidents_suppressed"] == p["incidents"], p  # the band covers what was seen
        assert p["detections_suppressed"] == p["detections"] and p["history_buckets"] > 100
        # a window that never matches (a weekday hour range that excludes the burst hours) would have suppressed none
        dow = dt.datetime.now(dt.timezone.utc).weekday()
        none = ex.preview(c, inc["id"], {"window": {"days": [(dow + 3) % 7], "start_hour": 0, "end_hour": 1}})
        assert none["computable"] is True and none["incidents_suppressed"] <= p["incidents_suppressed"]
        # creating it resolves the incident; the next tick opens nothing for the same burst (stored detections, no notice)
        ex.create(c, inc["id"], {"reason": "planned"}, "admin")
        sent = []
        tick.run_once(c, int(time.time()) + 60, sent.append, escalate_h=0)
        assert [n for n in sent if "Cache-miss" in n["title"]] == []
        c.close()


# --- owners ------------------------------------------------------------------------------------------------------------

@requires_postgres
def test_assign_checks_the_owner_is_a_real_principal_and_is_idempotent(db):
    c = _conn(db)
    iid = open_incident(c)
    out = st.assign(c, iid, "user", "ana", "admin")
    assert out["owner_type"] == "user" and out["owner_id"] == "ana" and out["owner_name"] == "Ana" and out["owner_valid"] is True
    assert [e["kind"] for e in out["events"]].count("assigned") == 1
    assert [e["kind"] for e in st.assign(c, iid, "user", "ana", "admin")["events"]].count("assigned") == 1  # same owner: no new event
    for t, i, code in (("user", "bob", "owner_not_found"), ("user", "nobody", "owner_not_found"), ("group", "ana", "owner_not_found"),
                       ("user", "svc", "owner_not_found"), ("user", "grp_ops", "owner_not_found"), ("robot", "ana", "bad_owner_type"),
                       ("user", "", "bad_owner"), ("unassigned", "ana", "bad_owner")):
        with pytest.raises(st.IncidentError) as e:
            st.assign(c, iid, t, i, "admin")
        assert e.value.code == code, (t, i, e.value.code)
    assert st.get_incident(c, iid)["owner_id"] == "ana"  # refused changes left the owner as it was
    g = st.assign(c, iid, "group", "grp_ops", "admin")
    assert g["owner_type"] == "group" and g["owner_name"] == "Ops"
    assert [i["id"] for i in st.list_incidents(c, assigned_to="ana")] == [iid]  # a member of the owning group
    assert st.list_incidents(c, assigned_to="zed") == [] and st.list_incidents(c, unassigned=True) == []
    cleared = st.assign(c, iid, "unassigned", "", "admin")
    assert cleared["owner_type"] == "unassigned" and cleared["owner_id"] == ""
    assert [i["id"] for i in st.list_incidents(c, unassigned=True)] == [iid]
    with pytest.raises(st.IncidentError) as e:
        st.assign(c, 99999, "user", "ana", "admin")
    assert e.value.code == "not_found"
    st.transition(c, iid, "resolved", "admin")
    with pytest.raises(st.IncidentError) as e:
        st.assign(c, iid, "user", "ana", "admin")
    assert e.value.code == "illegal_transition"
    c.close()


@requires_postgres
def test_a_disabled_owner_reads_as_unassigned_and_a_workspace_member_list_does_not_gate(db):
    c = _conn(db)
    iid = open_incident(c)
    st.assign(c, iid, "user", "ana", "admin")
    c.execute("UPDATE cc_principals SET status = 'disabled' WHERE principal_id = 'ana'")
    c.commit()
    got = st.get_incident(c, iid)
    assert got["owner_valid"] is False and got["owner_name"] == ""  # shown as unassigned, never a dangling name
    c.execute("UPDATE cc_principals SET status = 'active' WHERE principal_id = 'ana'")
    c.commit()
    assert st.get_incident(c, iid)["owner_valid"] is True  # back to active: valid again
    st.assign(c, iid, "unassigned", "", "admin")
    # incidents are the organisation's (install-wide aggregates), so a workspace member list does not gate the owner
    c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_default', 'org_default', 'Default') ON CONFLICT DO NOTHING")
    c.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, added_by) VALUES ('ws_default', 'bob', 'test') ON CONFLICT DO NOTHING")
    c.commit()
    assert st.assign(c, iid, "user", "ana", "admin")["owner_id"] == "ana"
    c.close()


# --- escalation --------------------------------------------------------------------------------------------------------

@requires_postgres
def test_escalation_is_one_time_for_an_open_unacknowledged_incident(db):
    c = _conn(db)
    iid = open_incident(c)
    st.assign(c, iid, "user", "ana", "admin")
    assert st.escalate_unacknowledged(c, NOW, 24) == []  # just opened
    c.execute("UPDATE cc_incidents SET created_at = NOW() - interval '25 hours'")
    c.commit()
    n = st.escalate_unacknowledged(c, NOW, 24)
    assert len(n) == 1 and n[0]["kind"] == "unacknowledged" and n[0]["incident_id"] == iid and n[0]["owner"] == "Ana" and n[0]["hours"] == 24
    assert st.escalate_unacknowledged(c, NOW, 24) == []  # once
    assert st.escalate_unacknowledged(c, NOW, 0) == []  # switched off
    d = st.get_incident(c, iid)
    assert [e["kind"] for e in d["events"]].count("escalation") == 1 and d["escalated"] is True
    j = open_incident(c, series="latency_ms")
    c.execute("UPDATE cc_incidents SET created_at = NOW() - interval '30 hours' WHERE id = %s", (j,))
    c.commit()
    st.transition(c, j, "acknowledged", "ana")
    assert st.escalate_unacknowledged(c, NOW, 24) == []  # acknowledged: a person has it
    c.close()


@requires_postgres
def test_escalation_across_replicas_fires_once(db):
    c = _conn(db)
    iid = open_incident(c)
    c.execute("UPDATE cc_incidents SET created_at = NOW() - interval '48 hours'")
    c.commit()
    c.close()
    out: list = []
    errors: list = []
    barrier = threading.Barrier(3)

    def replica():
        try:
            with _conn(db) as cc:
                barrier.wait()
                out.extend(st.escalate_unacknowledged(cc, NOW, 24))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=replica) for _ in range(3)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors, errors
    assert len(out) == 1 and out[0]["incident_id"] == iid
    with _conn(db) as cc:
        assert cc.execute("SELECT count(*) FROM cc_incident_events WHERE kind = 'escalation'").fetchone()[0] == 1


@requires_postgres
def test_a_reopened_incident_is_measured_from_the_reopening(db):
    c = _conn(db)
    iid = open_incident(c)
    c.execute("UPDATE cc_incidents SET created_at = NOW() - interval '72 hours'")
    c.commit()
    st.transition(c, iid, "resolved", "admin")
    st.transition(c, iid, "open", "admin")
    assert st.escalate_unacknowledged(c, NOW, 24) == []  # reopened just now
    c.close()


def test_escalation_hours_setting_defaults_and_off(monkeypatch):
    from context_compiler import anomaly_tick as tick
    assert tick.escalate_hours({}) == 24 and tick.escalate_hours({"CC_INCIDENT_ESCALATE_H": "6"}) == 6
    assert tick.escalate_hours({"CC_INCIDENT_ESCALATE_H": "off"}) == 0 and tick.escalate_hours({"CC_INCIDENT_ESCALATE_H": "x"}) == 24


def test_alert_text_mentions_the_owner_and_the_escalation(monkeypatch):
    from context_compiler import anomaly_tick as tick
    sent = []
    from context_compiler import alerts
    monkeypatch.setattr(alerts.AlertManager, "fire", lambda self, cond, sev, msg, **k: sent.append((cond, sev, msg)) or [])
    notify = tick.make_notifier({})
    notify({"kind": "unacknowledged", "incident_id": 7, "severity": "suspected", "title": "T", "hours": 24, "owner": "Ana"})
    notify({"kind": "opened", "incident_id": 8, "severity": "suspected", "title": "T", "owner": ""})
    assert "owner: Ana" in sent[0][2] and "unacknowledged for 24 hours" in sent[0][2]
    assert sent[1][2].endswith("unassigned")


# --- tenant isolation under the non-superuser role -------------------------------------------------------------------

@requires_postgres
def test_expectations_and_owner_columns_under_the_tenant_role():
    import psycopg
    from context_compiler import rls
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_expt") as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        apply_all_schemas(admin)
        admin.execute("INSERT INTO cc_principals (principal_id, kind, display_name) VALUES ('ana', 'user', 'Ana') ON CONFLICT DO NOTHING")
        rls.ensure_schema(admin)
        rls.ensure_roles(admin)
        with psycopg.connect(dsn) as c:
            iid = open_incident(c)
        def scoped(ws, org=None):
            """A connection under the tenant role; committed, so a later rollback does not undo the SET ROLE."""
            c = psycopg.connect(dsn)
            c.execute("SELECT set_config('app.workspace_ids', %s, false)", (ws,))
            if org:
                c.execute("SELECT set_config('app.org_ids', %s, false)", (org,))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            c.commit()
            return c
        with scoped("ws_default") as c:  # a tenant of the default workspace creates, lists, assigns
            assert c.execute("SELECT current_user").fetchone()[0] == rls.TENANT_ROLE
            c.rollback()
            with pytest.raises(st.IncidentError) as refused:  # no org scope: the identity rows are not visible, so fail closed
                st.assign(c, iid, "user", "ana", "tenant")
            assert refused.value.code == "owner_not_found"
        with scoped("ws_default", "org_default") as c:
            assert st.assign(c, iid, "user", "ana", "tenant")["owner_name"] == "Ana"
            e = mark(c, iid)  # (marking it expected resolves the incident, which then takes no owner)
            assert [x["id"] for x in ex.list_expectations(c)] == [e["id"]]
            assert ex.revoke(c, e["id"], "done", "tenant")["revoked_by"] == "tenant"
        for scope in ("ws_other", ""):
            with scoped(scope) as c:  # another workspace, and no workspace at all, see none of it
                assert c.execute("SELECT current_user").fetchone()[0] == rls.TENANT_ROLE
                c.rollback()
                assert ex.list_expectations(c, include_ended=True) == [], scope
                assert ex.get(c, e["id"]) is None
                with pytest.raises(st.IncidentError):
                    st.assign(c, iid, "unassigned", "", "intruder")
