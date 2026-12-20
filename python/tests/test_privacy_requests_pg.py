"""Reviewed subject scope: sibling isolation, export, dry run and atomic audited erase."""
import uuid

import psycopg
import pytest

from _scratch_pg import POSTGRES_DSN, scratch_dsn, requires_postgres
from context_compiler import privacy_requests as pr

pytestmark = requires_postgres


@pytest.fixture
def seeded():
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_privacy") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        c.execute("INSERT INTO cc_workspaces(workspace_id,org_id,name) VALUES ('ws_a','org_default','A'),('ws_b','org_default','B')")
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        for run, ws, title in ((a, "ws_a", "subject-private"), (b, "ws_b", "sibling-private")):
            c.execute("INSERT INTO cc_runs(run_id,title) VALUES(%s,%s)", (run, title))
            c.execute("INSERT INTO cc_run_workspaces(run_id,workspace_id) VALUES(%s,%s)", (run, ws))
        # A representative extension activity table proves inventory and FK ordering.
        c.execute("CREATE TABLE cc_privacy_test_events (id int PRIMARY KEY, run_id uuid REFERENCES cc_runs(run_id), body text)")
        c.execute("INSERT INTO cc_privacy_test_events VALUES(1,%s,'subject-data'),(2,%s,'sibling-data')", (a, b))
        yield c, {"case_id": "case-1", "org_id": "org_default", "workspace_id": "ws_a", "run_ids": [a]}, b


def test_export_dry_run_and_erase_preserve_sibling(seeded):
    c, m, sibling = seeded
    export = pr.process(c, m, action="export")
    assert export["records"]["cc_runs"][0]["title"] == "subject-private"
    assert export["counts"]["cc_privacy_test_events"] == 1
    assert "sibling-private" not in str(export)
    dry = pr.process(c, m, action="erase")
    assert not dry["applied"]
    assert c.execute("SELECT count(*) FROM cc_runs").fetchone()[0] == 2
    receipt = pr.process(c, m, action="erase", apply=True)
    assert receipt["applied"]
    assert c.execute("SELECT run_id::text FROM cc_runs").fetchall() == [(sibling,)]
    assert c.execute("SELECT body FROM cc_privacy_test_events").fetchall() == [("sibling-data",)]
    assert c.execute("SELECT count(*) FROM cc_audit_log WHERE action='privacy_erase'").fetchone()[0] == 1
    assert receipt["manual_review"]


def test_unknown_foreign_oversized_and_wrong_org_refuse(seeded):
    c, m, sibling = seeded
    for bad in ({**m, "org_id": "org_foreign"}, {**m, "run_ids": [sibling]},
                {**m, "run_ids": [str(uuid.uuid4())]}):
        with pytest.raises(ValueError):
            pr.process(c, bad, action="erase", apply=True)
    with pytest.raises(ValueError, match="row limit"):
        pr.process(c, m, action="export", max_rows=1)
    assert c.execute("SELECT count(*) FROM cc_runs").fetchone()[0] == 2


def test_audit_failure_rolls_back_erasure(seeded):
    c, m, sibling = seeded
    c.execute("ALTER TABLE cc_audit_log ADD CONSTRAINT reject_privacy_erase CHECK(action <> 'privacy_erase')")
    with pytest.raises(psycopg.errors.CheckViolation):
        pr.process(c, m, action="erase", apply=True)
    assert c.execute("SELECT count(*) FROM cc_runs").fetchone()[0] == 2
    assert c.execute("SELECT count(*) FROM cc_privacy_test_events").fetchone()[0] == 2


def test_unreviewed_descendant_refuses(seeded):
    c, m, _ = seeded
    child = str(uuid.uuid4())
    c.execute("INSERT INTO cc_runs(run_id,parent_run_id) VALUES(%s,%s)", (child, m["run_ids"][0]))
    with pytest.raises(ValueError, match="descendant"):
        pr.process(c, m, action="erase", apply=True)


def test_cli_export_and_preview_never_overwrite_and_apply_requires_pause(seeded, monkeypatch, tmp_path):
    import importlib.util
    import json
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "scripts" / "privacy_request.py"
    spec = importlib.util.spec_from_file_location("privacy_request_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    c, m, _ = seeded
    # psycopg's `info.dsn` leaves the password out: add the one the scratch server was reached with
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    monkeypatch.setenv("CC_PRIVACY_ADMIN_DSN", make_conninfo(c.info.dsn, password=conninfo_to_dict(POSTGRES_DSN).get("password") or ""))
    manifest, output = tmp_path / "case.json", tmp_path / "export.json"
    manifest.write_text(json.dumps(m))
    args = ["--manifest", str(manifest), "--output", str(output)]
    assert module.main(["export", *args]) == 0
    before = output.read_bytes()
    assert json.loads(before)["records"]["cc_runs"][0]["title"] == "subject-private"
    assert module.main(["export", *args]) == 1
    assert output.read_bytes() == before
    with pytest.raises(SystemExit) as error:
        module.main(["erase", *args, "--apply"])
    assert error.value.code == 2


def test_eval_scope_and_protected_output_are_included(seeded):
    c, m, _ = seeded
    c.execute("""INSERT INTO cc_eval_runs(run_id,workspace_id,dataset_name,dataset_version,dataset_hash)
        VALUES('eval-a','ws_a','dataset','1','hash'),('eval-b','ws_b','dataset','1','hash')""")
    c.execute("""INSERT INTO cc_eval_outputs(workspace_id,run_id,item_id,output)
        VALUES('ws_a','eval-a','i','protected-subject'),('ws_b','eval-b','i','protected-sibling')""")
    m = {**m, "eval_run_ids": ["eval-a"]}
    export = pr.process(c, m, action="export")
    assert export["records"]["cc_eval_outputs"][0]["output"] == "protected-subject"
    assert "protected-sibling" not in str(export)
    pr.process(c, m, action="erase", apply=True)
    assert c.execute("SELECT run_id FROM cc_eval_runs").fetchall() == [("eval-b",)]
    assert c.execute("SELECT run_id FROM cc_eval_outputs").fetchall() == [("eval-b",)]


def test_inconsistent_link_ownership_refuses_instead_of_silent_partial_export(seeded):
    c, m, _ = seeded
    c.execute("ALTER TABLE cc_privacy_test_events ADD COLUMN workspace_id text")
    c.execute("UPDATE cc_privacy_test_events SET workspace_id='ws_b'")
    with pytest.raises(ValueError, match="inconsistent workspace"):
        pr.process(c, m, action="export")
    assert c.execute("SELECT count(*) FROM cc_runs").fetchone()[0] == 2
