"""Approved encrypted revision -> local controlled calls -> encrypted pinned report. No paid service."""
import uuid

import pytest
from _scratch_pg import requires_postgres
from test_workflow_api_pg import api, dsn  # noqa: F401
from test_workbench import capture, provider  # noqa: F401
from context_compiler import workflow_client as client, workbench

pytestmark = requires_postgres


def test_run_exact_approved_revision_without_plaintext_files(api, capture, provider, monkeypatch, tmp_path):
    http, _, _ = api
    capture["workspace"] = "ws_api"
    capture["endpoint"] = provider[0]
    workflow = str(uuid.uuid4())
    base = f"/api/workbench/workflows/{workflow}/versions"
    snapshot = {"schema": 1, "messages": [{"role": "user", "content": capture["input"]}], "events": [], "configuration": {"policy_version": "fixed-v1"}, "case": capture}
    response = http.post(base, json={"snapshot": snapshot, "capture_content": True})
    assert response.status_code == 200, response.text
    row = response.json(); path = base + "/" + row["version_id"]
    assert http.post(path + "/review", headers={"x-test-user": "reviewer"}).status_code == 200
    class Application:
        def call(self, path, body=None):
            r = http.get(path) if body is None else http.post(path, json=body)
            assert r.status_code == 200, r.text
            return r.json()
    monkeypatch.setenv("CC_INSTALL_MODE", "local")  # separate local CLI, server context still explicitly scoped by the test middleware
    monkeypatch.chdir(tmp_path)
    report = client.run_version("", "ws_api", workflow, row["version_id"], b"x" * 32, allow_content=True, allow_model_calls=True, client=Application())
    assert report["summary"]["candidate_passed"] == 3
    assert report["stored"]["version_id"] == row["version_id"]
    assert report["stored"]["promotion_allowed"] is False
    assert list(tmp_path.iterdir()) == []
    encrypted_report = http.get(path + "/experiments/" + report["stored"]["experiment_id"]).json()
    assert encrypted_report["report"]["workflow_reference"]["digest"] == row["digest"]
    observed = encrypted_report["report"]["trials"][0]["transcript"]["model_calls"][0]
    assert observed["request"]["messages"][-1]["content"] == capture["input"]
    assert observed["response"]["choices"][0]["message"]["content"] == "unknown"
    assert "Authorization" not in str(observed)
    assert len(provider[1]) == 6


def test_missing_review_refuses_before_model_call(api, capture, provider, monkeypatch):
    http, _, _ = api
    workflow = str(uuid.uuid4()); capture["workspace"] = "ws_api"; capture["endpoint"] = provider[0]
    snapshot = {"schema": 1, "messages": [{"role": "user", "content": capture["input"]}], "events": [], "configuration": {}, "case": capture}
    base = f"/api/workbench/workflows/{workflow}/versions"
    row = http.post(base, json={"snapshot": snapshot, "capture_content": True}).json()
    class Application:
        def call(self, path, body=None):
            return http.get(path).json()
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    with pytest.raises(workbench.Refused, match="approved_revision_required"):
        client.run_version("", "ws_api", workflow, row["version_id"], b"x" * 32, allow_content=True, allow_model_calls=True, client=Application())
    assert not provider[1]
