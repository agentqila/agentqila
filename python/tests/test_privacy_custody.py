"""Custody (telemetry stage 2, task S5a): sealed copies at write time, dual-control re-identification, retention.

The raw principal is sealed to the workspace's recipient public key only in pseudonymised_controlled with a recipient
(never in aggregate_only, standard or a degraded profile); a request needs two distinct custodians (neither the
requester); release is single use and time-boxed; every transition is audited without a raw principal or token."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import _core, privacy_custody as pc, privacy_stage as ps, telemetry_rules, workspace_erase
from context_compiler import workspace_store

pytestmark = requires_postgres

KEY = bytes(range(32))
PRINCIPAL = "alice@example.com"
OTHER = "bob@example.test"
REASON = "suspected credential misuse, ticket SEC-1234"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    ps._reset_for_tests()
    monkeypatch.setattr(ps, "_install_key", lambda: KEY)
    yield
    ps._reset_for_tests()


@pytest.fixture(scope="module")
def keys():
    return _core.telemetry_seal_keypair()


@pytest.fixture
def db():
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_custody") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        yield c


def prof(mode, public=None, retention=90):
    p = {"version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]), "mode": mode,
         "retention_days": retention}
    if public:
        p["recipients"] = [{"key_id": "custodian-1", "public_key": public}]
    return p


def workspace(c, ws, mode, public=None, retention=90):
    c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s) "
              "ON CONFLICT DO NOTHING", (ws, ws))
    if mode == "standard":
        return
    raw = '[1, 2]' if mode == "degraded" else json.dumps(prof(mode, public, retention))
    c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) "
              "VALUES (%s, jsonb_build_object('telemetry_schema', %s::jsonb))", (ws, raw))
    ps._reset_for_tests()


def run(c, ws, principal=PRINCIPAL):
    rid = str(uuid.uuid4())
    workspace_store.attribute_run(c, {"run_id": rid, "workspace": ws, "principal": principal, "chain": [principal]})
    return c.execute("SELECT principal_id, principal_sealed FROM cc_run_workspaces WHERE run_id = %s",
                     (rid,)).fetchone(), rid


@pytest.fixture
def ready(db, keys):
    """ws_a in pseudonymised_controlled with a recipient and two runs of PRINCIPAL; a pending request."""
    workspace(db, "ws_a", "pseudonymised_controlled", keys[1])
    (pseudo, sealed), _ = run(db, "ws_a")
    run(db, "ws_a")
    rid = pc.request(db, "ws_a", "admin1", pseudo, REASON)
    return db, pseudo, rid


def test_the_sealed_copy_opens_with_the_private_key_and_not_with_a_wrong_one(db, keys):
    workspace(db, "ws_a", "pseudonymised_controlled", keys[1])
    (pseudo, sealed), _ = run(db, "ws_a")
    assert pseudo != PRINCIPAL and sealed.startswith("enc1:custodian-1:") and PRINCIPAL not in sealed
    assert _core.telemetry_seal_open(sealed, keys[0]) == PRINCIPAL
    wrong = _core.telemetry_seal_keypair()[0]
    with pytest.raises(ValueError) as e:
        _core.telemetry_seal_open(sealed, wrong)
    assert wrong not in str(e.value) and sealed not in str(e.value)
    with pytest.raises(ValueError):
        _core.telemetry_seal_open(sealed, "not-a-key")


@pytest.mark.parametrize("mode", ["aggregate_only", "standard", "degraded"])
def test_no_sealed_copy_outside_pseudonymised_controlled(db, keys, mode):
    workspace(db, "ws_m", mode, keys[1])
    (_, sealed), _ = run(db, "ws_m")
    assert sealed is None
    assert pc.seal_principal(db, "ws_m", PRINCIPAL) is None


def test_a_sealed_copy_needs_a_recipient(db):
    workspace(db, "ws_n", "pseudonymised_controlled")
    (pseudo, sealed), _ = run(db, "ws_n")
    assert sealed is None and pseudo and pseudo != PRINCIPAL


def test_a_seal_failure_stores_null_never_raw(db, keys, monkeypatch):
    workspace(db, "ws_a", "pseudonymised_controlled", keys[1])
    before = pc.status()["seal_failures"]

    def boom(*a):
        raise ValueError("x")
    monkeypatch.setattr(pc._core, "telemetry_seal", boom)
    (_, sealed), _ = run(db, "ws_a")
    assert sealed is None and pc.status()["seal_failures"] == before + 1


def test_one_approval_is_not_enough_two_distinct_custodians_are(ready):
    c, _, rid = ready
    assert pc.approve(c, "ws_a", rid, "cust1", True) == "requested"
    with pytest.raises(pc.CustodyError) as e:
        pc.release(c, "ws_a", rid, "cust1", True)
    assert e.value.code == "not_approved"
    with pytest.raises(pc.CustodyError) as e:
        pc.approve(c, "ws_a", rid, "cust1", True)
    assert e.value.code == "already_approved"
    assert pc.approve(c, "ws_a", rid, "cust2", True) == "approved"


def test_requester_and_non_custodian_cannot_approve(ready):
    c, _, rid = ready
    with pytest.raises(pc.CustodyError) as e:
        pc.approve(c, "ws_a", rid, "admin1", True)
    assert e.value.code == "self_approval"
    with pytest.raises(pc.CustodyError) as e:
        pc.approve(c, "ws_a", rid, "cust1", False)
    assert e.value.code == "not_found"  # the same answer as an unknown id
    with pytest.raises(pc.CustodyError) as e:
        pc.release(c, "ws_a", str(uuid.uuid4()), "cust1", False)
    assert e.value.code == "not_found"


@pytest.mark.parametrize("requester,approver", [
    ("alice", "Alice"), ("alice", "alice "), ("ALICE", " alice"),
    ("Jos\u00e9", "Jose\u0301"),  # NFC vs NFD of the same name
    ("a" * 300, "A" * 300), ("a" * 255, "a" * 300),  # truncation cannot make two names differ
])
def test_the_requester_in_another_spelling_is_still_the_requester(ready, requester, approver):
    c, pseudo, _ = ready
    rid = pc.request(c, "ws_a", requester, pseudo, REASON)
    with pytest.raises(pc.CustodyError) as e:
        pc.approve(c, "ws_a", rid, approver, True)
    assert e.value.code == "self_approval"


def test_one_person_in_two_spellings_approves_once(ready):
    c, _, rid = ready
    assert pc.approve(c, "ws_a", rid, "Ren\u00e9", True) == "requested"
    for again in ("ren\u00e9", " RENE\u0301 ", "Rene\u0301"):
        with pytest.raises(pc.CustodyError) as e:
            pc.approve(c, "ws_a", rid, again, True)
        assert e.value.code == "already_approved"
    rows = c.execute("SELECT approver FROM cc_reident_approvals WHERE request_id = %s", (rid,)).fetchall()
    assert rows == [("ren\u00e9",)]
    with pytest.raises(pc.CustodyError) as e:
        pc.approve(c, "ws_a", rid, "   ", True)
    assert e.value.code == "actor"


def test_status_is_checked_by_the_database(ready):
    import psycopg
    c, _, rid = ready
    with pytest.raises(psycopg.errors.CheckViolation):
        c.execute("UPDATE cc_reident_requests SET status = 'bogus' WHERE id = %s", (rid,))


def test_release_is_single_use_and_returns_tokens_that_open(ready, keys):
    c, _, rid = ready
    pc.approve(c, "ws_a", rid, "cust1", True)
    pc.approve(c, "ws_a", rid, "cust2", True)
    with pytest.raises(pc.CustodyError) as e:
        pc.release(c, "ws_a", rid, "cust1", False)
    assert e.value.code == "not_found"
    tokens = pc.release(c, "ws_a", rid, "cust1", True)
    assert len(tokens) == 2 and {_core.telemetry_seal_open(t, keys[0]) for t in tokens} == {PRINCIPAL}
    with pytest.raises(pc.CustodyError) as e:
        pc.release(c, "ws_a", rid, "cust2", True)
    assert e.value.code == "already_released"
    row = c.execute("SELECT status, released_at FROM cc_reident_requests WHERE id = %s", (rid,)).fetchone()
    assert row[0] == "released" and row[1] is not None


def test_an_expired_request_cannot_be_approved_or_released(ready):
    c, _, rid = ready
    pc.approve(c, "ws_a", rid, "cust1", True)
    pc.approve(c, "ws_a", rid, "cust2", True)
    c.execute("UPDATE cc_reident_requests SET expires_at = NOW() - interval '1 second' WHERE id = %s", (rid,))
    with pytest.raises(pc.CustodyError) as e:
        pc.release(c, "ws_a", rid, "cust1", True)
    assert e.value.code == "expired"
    rid2 = pc.request(c, "ws_a", "admin1", ready[1], REASON)
    c.execute("UPDATE cc_reident_requests SET expires_at = NOW() - interval '1 second' WHERE id = %s", (rid2,))
    with pytest.raises(pc.CustodyError) as e:
        pc.approve(c, "ws_a", rid2, "cust1", True)
    assert e.value.code == "expired"


def test_request_validation(db, keys):
    workspace(db, "ws_a", "pseudonymised_controlled", keys[1], retention=90)
    workspace(db, "ws_b", "pseudonymised_controlled", keys[1])
    (pseudo, _), _ = run(db, "ws_a")
    (pseudo_b, _), _ = run(db, "ws_b", OTHER)
    for reason in ("", "short", "x" * 501, None):
        with pytest.raises(pc.CustodyError) as e:
            pc.request(db, "ws_a", "admin1", pseudo, reason)
        assert e.value.code == "reason"
    with pytest.raises(pc.CustodyError) as e:
        pc.request(db, "ws_a", "admin1", pseudo_b, REASON)  # a pseudonym of another workspace
    assert e.value.code == "unknown_pseudonym"
    with pytest.raises(pc.CustodyError) as e:
        pc.request(db, "ws_a", "admin1", PRINCIPAL, REASON)  # a raw name is never a subject
    assert e.value.code == "unknown_pseudonym"
    rid = pc.request(db, "ws_a", "admin1", pseudo, REASON)
    days = db.execute("SELECT extract(epoch FROM expires_at - created_at) / 86400 FROM cc_reident_requests "
                      "WHERE id = %s", (rid,)).fetchone()[0]
    assert 29.9 < float(days) <= 30.01  # retention 90 capped at 30


def test_cross_workspace_request_ids_are_invisible(ready, keys):
    c, _, rid = ready
    workspace(c, "ws_b", "pseudonymised_controlled", keys[1])
    for fn in (lambda: pc.approve(c, "ws_b", rid, "cust1", True), lambda: pc.release(c, "ws_b", rid, "cust1", True)):
        with pytest.raises(pc.CustodyError) as e:
            fn()
        assert e.value.code == "not_found"
    assert pc.list_requests(c, "ws_b") == []
    with pytest.raises(pc.CustodyError):
        pc.approve(c, "ws_a", "not-a-uuid", "cust1", True)


def test_list_has_no_tokens_or_raw_principal(ready):
    c, pseudo, rid = ready
    pc.approve(c, "ws_a", rid, "cust1", True)
    rows = pc.list_requests(c, "ws_a")
    assert [r["id"] for r in rows] == [rid] and rows[0]["approvers"] == ["cust1"]
    assert rows[0]["subject_pseudonym"] == pseudo and rows[0]["status"] == "requested"
    dump = json.dumps(rows, default=str)
    assert PRINCIPAL not in dump and "enc1:" not in dump


def test_audit_rows_carry_no_raw_principal_or_token(ready):
    c, _, rid = ready
    pc.approve(c, "ws_a", rid, "cust1", True)
    pc.approve(c, "ws_a", rid, "cust2", True)
    tokens = pc.release(c, "ws_a", rid, "cust1", True)
    c.execute("UPDATE cc_reident_requests SET expires_at = NOW() - interval '1 day' WHERE id = %s", (rid,))
    pc.purge(c, "ws_a")
    kinds = [r[0] for r in c.execute("SELECT kind FROM cc_privacy_audit WHERE workspace_id = 'ws_a' ORDER BY id")]
    assert kinds == ["reident_request", "reident_approve", "reident_approve", "reident_release", "reident_purge"]
    dump = json.dumps([list(map(str, r)) for r in c.execute("SELECT * FROM cc_privacy_audit").fetchall()])
    assert PRINCIPAL not in dump and "enc1" not in dump and not any(t in dump for t in tokens)


def test_purge_removes_expired_requests_and_nulls_old_sealed_copies(ready, keys):
    c, pseudo, rid = ready
    pc.approve(c, "ws_a", rid, "cust1", True)
    keep = pc.request(c, "ws_a", "admin1", pseudo, REASON)
    c.execute("UPDATE cc_reident_requests SET expires_at = NOW() - interval '1 second' WHERE id = %s", (rid,))
    (_, _), old = run(c, "ws_a")
    c.execute("UPDATE cc_run_workspaces SET attributed_at = NOW() - interval '91 days' WHERE run_id = %s", (old,))
    out = pc.purge(c, "ws_a")
    assert out == {"requests": 1, "approvals": 1, "sealed_cleared": 1}
    assert [r["id"] for r in pc.list_requests(c, "ws_a")] == [keep]
    assert c.execute("SELECT principal_sealed FROM cc_run_workspaces WHERE run_id = %s", (old,)).fetchone()[0] is None
    assert c.execute("SELECT count(*) FROM cc_run_workspaces WHERE workspace_id = 'ws_a' "
                     "AND principal_sealed IS NOT NULL").fetchone()[0] == 2
    assert c.execute("SELECT count(*) FROM cc_reident_approvals WHERE request_id = %s", (rid,)).fetchone()[0] == 0


def test_erase_removes_requests_approvals_and_sealed_copies(ready, keys):
    c, pseudo, rid = ready
    pc.approve(c, "ws_a", rid, "cust1", True)
    workspace(c, "ws_b", "pseudonymised_controlled", keys[1])
    (pb, _), _ = run(c, "ws_b", OTHER)
    rb = pc.request(c, "ws_b", "admin1", pb, REASON)
    pc.approve(c, "ws_b", rb, "cust1", True)
    out = workspace_erase.erase_workspace_data(c, "ws_a")
    assert out["cc_reident_requests"] == 1 and out["cc_reident_approvals"] == 1
    for t, col in (("cc_reident_requests", "workspace_id"), ("cc_reident_approvals", "workspace_id"),
                   ("cc_run_workspaces", "workspace_id")):
        assert c.execute(f"SELECT count(*) FROM {t} WHERE {col} = 'ws_a'").fetchone()[0] == 0, t
        assert c.execute(f"SELECT count(*) FROM {t} WHERE {col} = 'ws_b'").fetchone()[0] >= 1, t


def test_cli_opens_a_token_from_a_key_file(keys, tmp_path, capsys):
    token = _core.telemetry_seal(PRINCIPAL, "custodian-1", keys[1])
    f = tmp_path / "custodian.key"
    f.write_text(keys[0] + "\n")
    assert pc.main(["open", "--token", token, "--key-file", str(f)]) == 0
    assert capsys.readouterr().out.strip() == PRINCIPAL
    f.write_text(_core.telemetry_seal_keypair()[0])
    assert pc.main(["open", "--token", token, "--key-file", str(f)]) == 2
    err = capsys.readouterr().err
    assert token not in err and PRINCIPAL not in err


def test_request_refuses_a_pseudonym_with_no_sealed_copy(db, keys):
    """Rows migrated from raw (or written before a recipient existed) have no sealed copy: a request would release
    nothing, so it is refused exactly like an unknown pseudonym."""
    workspace(db, "ws_a", "pseudonymised_controlled", keys[1])
    (pseudo, sealed), rid = run(db, "ws_a")
    assert sealed
    db.execute("UPDATE cc_run_workspaces SET principal_sealed = NULL WHERE run_id = %s", (rid,))
    with pytest.raises(pc.CustodyError) as e:
        pc.request(db, "ws_a", "admin1", pseudo, REASON)
    assert e.value.code == "unknown_pseudonym"
    (pseudo2, _), _ = run(db, "ws_a", OTHER)
    assert pc.request(db, "ws_a", "admin1", pseudo2, REASON)
