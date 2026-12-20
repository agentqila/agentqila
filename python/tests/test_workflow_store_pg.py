"""Encrypted workflow history against a throwaway PostgreSQL database, never the live database."""
import copy
import json
import uuid

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import workflow_store as ws, privacy_mode as pm, key_management as km

pytestmark = requires_postgres


@pytest.fixture(scope="module")
def dsn():
    import psycopg
    with scratch_dsn("cc_workflow") as value:
        with psycopg.connect(value, autocommit=True) as c:
            c.execute(ws.SCHEMA_SQL)
        yield value


@pytest.fixture
def store(dsn, monkeypatch):
    import psycopg
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "22" * 32)
    monkeypatch.setenv("CC_PRIVACY_MODE", "standard")
    km.set_ring(None)
    pm.set_resolver(pm.PrivacyResolver())
    with psycopg.connect(dsn, autocommit=True) as conn:
        yield ws.Store(conn, "ws_" + uuid.uuid4().hex[:8])
    km.set_ring(None)
    pm.set_resolver(pm.PrivacyResolver())


@pytest.fixture
def snapshot():
    return {"schema": 1, "messages": [{"role": "user", "content": "private alice@example.com user prompt"},
            {"role": "assistant", "content": "private model response"}],
            "events": [{"kind": "tool_result", "evidence": "operator_supplied", "payload": {"arguments": {"path": "private-file"}, "output": "private tool output"}}],
            "configuration": {"policy_version": "policy-v1", "model": "test-model"}, "case": None}


def test_complete_prompt_response_encrypted_at_rest_and_restored(store, snapshot):
    workflow = str(uuid.uuid4())
    row = store.append(workflow, None, snapshot, "alice@example.com", capture_content=True)
    raw = store.conn.execute("SELECT ciphertext FROM cc_workflow_artifacts WHERE version_id=%s", (row["version_id"],)).fetchone()[0]
    assert raw.startswith("ccenc2:")
    assert all(text not in raw for text in ("private", "alice@example.com", "private model response"))
    restored = store.get(workflow, row["version_id"], content=True)
    assert restored["snapshot"] == snapshot
    assert "alice@example.com" not in json.dumps(store.versions(workflow))
    assert "snapshot" not in store.get(workflow, row["version_id"])
    with pytest.raises(KeyError):
        ws.Store(store.conn, "ws_foreign").get(workflow, row["version_id"], content=True)


def test_metadata_default_never_persists_prompt(store, snapshot):
    row = store.append(str(uuid.uuid4()), None, snapshot, "a")
    assert not row["captures_content"]
    assert store.conn.execute("SELECT COUNT(*) FROM cc_workflow_artifacts WHERE version_id=%s", (row["version_id"],)).fetchone()[0] == 0
    assert "private" not in json.dumps(row)


def test_expiry_batches_are_bounded_scoped_and_skip_locked_rows(store, snapshot, dsn):
    import psycopg
    versions = []
    for workspace in (store.workspace, store.workspace, "other_" + uuid.uuid4().hex[:8]):
        other = ws.Store(store.conn, workspace)
        row = other.append(str(uuid.uuid4()), None, snapshot, "author", capture_content=True)
        # Test fixture: reinsert the immutable artifact with a past expiry.
        artifact = store.conn.execute("DELETE FROM cc_workflow_artifacts WHERE workspace_id=%s AND version_id=%s RETURNING workspace_id,workflow_id,version_id,ciphertext", (workspace, row["version_id"])).fetchone()
        store.conn.execute("INSERT INTO cc_workflow_artifacts VALUES (%s,%s,%s,%s,NOW()-INTERVAL '1 day')", artifact)
        versions.append((workspace, row["version_id"]))
    with psycopg.connect(dsn) as locked:
        locked.execute("SELECT 1 FROM cc_workflow_artifacts WHERE workspace_id=%s AND version_id=%s FOR UPDATE", versions[0])
        counts = ws.purge_expired(store.conn, workspace=store.workspace, limit=1)
        assert counts["cc_workflow_artifacts"] == 1
        assert store.conn.execute("SELECT COUNT(*) FROM cc_workflow_artifacts WHERE workspace_id=%s", (store.workspace,)).fetchone()[0] == 1
        locked.rollback()
    assert ws.purge_expired(store.conn, workspace=store.workspace, limit=1)["cc_workflow_artifacts"] == 1
    assert store.conn.execute("SELECT 1 FROM cc_workflow_artifacts WHERE workspace_id=%s AND version_id=%s", versions[2]).fetchone()
    assert len(store.versions(store.conn.execute("SELECT workflow_id FROM cc_workflow_versions WHERE workspace_id=%s LIMIT 1", (store.workspace,)).fetchone()[0])) == 1
    for limit in (0, 1001, True):
        with pytest.raises(ValueError, match="maintenance_limit"):
            ws.purge_expired(store.conn, limit=limit)


def test_revisions_approval_conflicts_and_immutability(store, snapshot):
    import psycopg
    workflow = str(uuid.uuid4())
    first = store.append(workflow, None, snapshot, "author", capture_content=True)
    with pytest.raises(ws.Refused, match="distinct_authenticated"):
        store.review(workflow, first["version_id"], "author")
    store.review(workflow, first["version_id"], "reviewer")
    edited = copy.deepcopy(snapshot)
    edited["messages"][0]["content"] = "new prompt"
    second = store.append(workflow, first["version_id"], edited, "author", capture_content=True)
    assert second["digest"] != first["digest"] and not second["reviewer_ref"]
    assert store.get(workflow, first["version_id"], content=True)["snapshot"] == snapshot
    with pytest.raises(ws.Conflict):
        store.append(workflow, first["version_id"], snapshot, "author")
    with pytest.raises(psycopg.Error, match="immutable_workflow_record"):
        store.conn.execute("UPDATE cc_workflow_versions SET digest='tampered' WHERE workspace_id=%s AND version_id=%s", (store.workspace, first["version_id"]))
    for change in ("ciphertext=ciphertext||'tampered'", "expires_at=expires_at+INTERVAL '1 day'"):
        with pytest.raises(psycopg.Error, match="immutable_workflow_record"):
            store.conn.execute(f"UPDATE cc_workflow_artifacts SET {change} WHERE workspace_id=%s AND version_id=%s", (store.workspace, first["version_id"]))
    assert store.compare(workflow, first["version_id"], second["version_id"])["changed_paths"] == ["/messages/0"]


def test_reports_pinned_encrypted_and_retention_deletion_preserves_metadata(store, snapshot):
    workflow = str(uuid.uuid4())
    row = store.append(workflow, None, snapshot, "author", capture_content=True, retention_days=1)
    store.review(workflow, row["version_id"], "reviewer")
    report = {"workflow_reference": {"workflow_id": workflow, "version_id": row["version_id"], "digest": row["digest"]}, "output": "private response from a model"}
    with pytest.raises(ws.Conflict):
        store.experiment(workflow, row["version_id"], "wrong", report, "author")
    result = store.experiment(workflow, row["version_id"], row["digest"], report, "author")
    ct, expiry = store.conn.execute("SELECT ciphertext,expires_at FROM cc_workflow_experiments WHERE experiment_id=%s", (result["experiment_id"],)).fetchone()
    artifact_expiry = store.conn.execute("SELECT expires_at FROM cc_workflow_artifacts WHERE version_id=%s", (row["version_id"],)).fetchone()[0]
    assert "private" not in ct and expiry <= artifact_expiry
    assert store.get_experiment(workflow, row["version_id"], result["experiment_id"])["report"] == report
    store.delete_content(workflow, row["version_id"])
    assert store.get(workflow, row["version_id"])["digest"] == row["digest"]
    with pytest.raises(KeyError):
        store.get(workflow, row["version_id"], content=True)
    assert not store.experiments(workflow, row["version_id"])


def test_missing_wrong_keys_and_sealed_fail_closed(store, snapshot, monkeypatch):
    workflow = str(uuid.uuid4())
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    with pytest.raises(ws.Refused, match="encryption_key_required"):
        store.append(workflow, None, snapshot, "author", capture_content=True)
    assert not store.conn.execute("SELECT 1 FROM cc_workflows WHERE workflow_id=%s", (workflow,)).fetchone()
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "22" * 32)
    row = store.append(workflow, None, snapshot, "author", capture_content=True)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "33" * 32)
    with pytest.raises(ws.Refused, match="decryption_unavailable"):
        store.get(workflow, row["version_id"], content=True)
    monkeypatch.setattr(pm, "current_mode", lambda workspace=None: "sealed")
    with pytest.raises(ws.Refused, match="refused_sealed"):
        store.get(workflow, row["version_id"], content=True)


def test_ciphertext_swap_is_rejected(store, snapshot):
    workflow = str(uuid.uuid4())
    row = store.append(workflow, None, snapshot, "a", capture_content=True)
    ct = store.conn.execute("SELECT ciphertext FROM cc_workflow_artifacts WHERE version_id=%s", (row["version_id"],)).fetchone()[0]
    with pytest.raises(ws.Refused):
        ws.open_sealed(ct, store.workspace, "different-context")
    with pytest.raises(ws.Refused):
        ws.open_sealed(ct, "ws_another", f"workflow/{workflow}/{row['version_id']}")


def test_envelope_key_provider_path_and_disabled_key(store, snapshot, monkeypatch):
    from context_compiler import _core
    from test_key_management import FakeKms
    kms = FakeKms()
    crypto = _core.EnvelopeCrypto(provider=kms)
    monkeypatch.setattr(km, "encrypt_for", lambda workspace, text, column: crypto.encrypt(text, "org_test", workspace, column))
    monkeypatch.setattr(pm, "decrypt", lambda token, workspace=None, column="": crypto.decrypt(token, "org_test", workspace, column))
    row = store.append(str(uuid.uuid4()), None, snapshot, "a", capture_content=True)
    restored = store.get(row["workflow_id"], row["version_id"], content=True)
    assert restored["snapshot"] == snapshot and "wrap" in kms.calls and "unwrap" in kms.calls
    # Invalidate cached data keys as the key-ring disable path does.
    kms.state = "disabled"; crypto.invalidate(None)
    with pytest.raises(ws.Refused, match="decryption_unavailable"):
        store.get(row["workflow_id"], row["version_id"], content=True)


def test_canaries_never_appear_in_database_cells(store, snapshot):
    import sys
    from pathlib import Path
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts.sandbox_e2e.leakage import canary, matrix
    markers = canary.CanarySet(); values = markers.for_path("workflow")
    snapshot["messages"][0]["content"] = " ".join(values.values())
    row = store.append(str(uuid.uuid4()), None, snapshot, "actor", capture_content=True)
    for table in ("cc_workflows", "cc_workflow_versions", "cc_workflow_artifacts"):
        records = store.conn.execute(f"SELECT row_to_json(t)::text FROM {table} t WHERE workspace_id=%s", (store.workspace,)).fetchall()
        assert not markers.matcher().scan(json.dumps(records))
    restored = store.get(row["workflow_id"], row["version_id"], content=True)["snapshot"]
    assert values["PROMPT"] in restored["messages"][0]["content"]
    assert values["PII_EMAIL"] in restored["messages"][0]["content"]
    assert values["SECRET"] not in restored["messages"][0]["content"]
    assert matrix.classify("db", "cc_workflow_artifacts.ciphertext") == "workflow_ciphertext"
    assert matrix.classify("db", "cc_workflow_versions.digest") == "workflow_metadata"


def test_simultaneous_edits_cannot_overwrite_each_other(store, snapshot, dsn):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import psycopg
    workflow = str(uuid.uuid4())
    first = store.append(workflow, None, snapshot, "author", capture_content=True)
    ready = threading.Barrier(2)
    def write(number):
        with psycopg.connect(dsn, autocommit=True) as conn:
            other = ws.Store(conn, store.workspace)
            edited = copy.deepcopy(snapshot); edited["messages"][0]["content"] = f"edit-{number}"
            ready.wait(timeout=10)
            try:
                return other.append(workflow, first["version_id"], edited, "author", capture_content=True)
            except ws.Conflict:
                return None
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, (1, 2)))
    assert sum(result is not None for result in results) == 1
    assert len(store.versions(workflow)) == 2


def test_record_shape_defaults_to_supplied_and_links_captured_run(store, snapshot):
    store.conn.execute(ws.SCHEMA_SQL)  # additive migration is re-runnable
    old = store.append(str(uuid.uuid4()), None, snapshot, "a")
    assert old["origin"] == "supplied" and old["run_id"] is None and old["definition_fingerprint"] is None
    fp = ws.fingerprint(store.workspace, definition={"system": "Be brief.", "tools": [], "model": "m"})["fingerprint"]
    row = store.append(str(uuid.uuid4()), None, snapshot, "a", origin="captured", run_id="run-1", definition_fingerprint=fp)
    assert (row["origin"], row["run_id"], row["definition_fingerprint"]) == ("captured", "run-1", fp)
    with pytest.raises(ws.Refused):
        store.append(str(uuid.uuid4()), None, snapshot, "a", origin="observed")
    with pytest.raises(Exception):
        store.conn.execute("INSERT INTO cc_workflows(workspace_id,workflow_id) VALUES (%s,%s)", (store.workspace, w := str(uuid.uuid4())))
        store.conn.execute("""INSERT INTO cc_workflow_versions(workspace_id,workflow_id,version_id,ordinal,digest,actor_ref,message_count,event_count,origin)
            VALUES (%s,%s,%s,1,'d','a',1,0,'observed')""", (store.workspace, w, str(uuid.uuid4())))



def test_schema_rerun_keeps_the_origin_check_without_re_adding_it(dsn):
    import psycopg
    q = "SELECT oid FROM pg_constraint WHERE conname='cc_workflow_versions_origin_check'"
    with psycopg.connect(dsn, autocommit=True) as c:
        before = c.execute(q).fetchall()
        c.execute(ws.SCHEMA_SQL)
        after = c.execute(q).fetchall()
    assert len(before) == 1 and before == after  # same constraint object: not dropped and re-added


def test_report_import_review_gate_accepts_person_approval_not_rule_approval(store, snapshot):
    """W19: reviewed imports; person-approved imports; rule-approved or unapproved, unreviewed, is refused."""
    def version():
        workflow = str(uuid.uuid4())
        row = store.append(workflow, None, snapshot, "author", capture_content=True)
        report = {"workflow_reference": {"workflow_id": workflow, "version_id": row["version_id"], "digest": row["digest"]}}
        return workflow, row, report
    workflow, row, report = version()
    store.review(workflow, row["version_id"], "reviewer")
    assert store.experiment(workflow, row["version_id"], row["digest"], report, "author")["experiment_id"]
    workflow, row, report = version()
    store.approve(workflow, row["version_id"], "approver")
    assert store.experiment(workflow, row["version_id"], row["digest"], report, "author")["experiment_id"]
    workflow, row, report = version()
    store.conn.execute("INSERT INTO cc_workflow_approvals(workspace_id,workflow_id,version_id,digest,rule_id) VALUES (%s,%s,%s,%s,%s)",
                       (store.workspace, workflow, row["version_id"], row["digest"], ws.APPROVAL_RULE_ID))
    with pytest.raises(ws.Refused, match="workflow_revision_review_required"):
        store.experiment(workflow, row["version_id"], row["digest"], report, "author")
    workflow, row, report = version()
    with pytest.raises(ws.Refused, match="workflow_revision_review_required"):
        store.experiment(workflow, row["version_id"], row["digest"], report, "author")


def test_the_per_workspace_purge_runs_under_the_tenant_role(dsn):
    """A request purges its workspace's expired rows on a tenant connection, where the role may append and delete the
    ciphertext tables but not update them: a row lock (FOR UPDATE) needs UPDATE, so the purge must not ask for one there
    (every workflow write answered 503 before)."""
    import psycopg
    from context_compiler import rls
    with psycopg.connect(dsn, autocommit=True) as c:
        for t in ("cc_workflow_artifacts", "cc_workflow_experiments", "cc_workflow_run_links", "cc_workflows"):
            c.execute(rls._grant_sql(t, "direct"))
    with psycopg.connect(dsn) as c:
        c.execute(f"SET ROLE {rls.TENANT_ROLE}") if c.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (rls.TENANT_ROLE,)).fetchone() else pytest.skip("no tenant role")
        c.execute("SELECT set_config('app.workspace_ids', 'ws_x', false)")
        counts = ws.purge_expired(c, workspace="ws_x")
        assert set(counts) == {"cc_workflow_run_links", "cc_workflow_experiments", "cc_workflow_artifacts"}
        c.rollback()
