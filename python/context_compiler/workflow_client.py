"""Run an approved application revision in memory; persist the report encrypted on the server."""
import json
import os
import urllib.parse
import urllib.request
import uuid

from context_compiler import eval_net, workbench


class Client:
    """TLS-authenticated application calls, without redirects or plaintext artifact files."""

    def __init__(self, server, workspace, token):
        parsed = urllib.parse.urlsplit(server)
        local = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1") and not eval_net.shared_mode()
        if (not token or parsed.username or parsed.password or parsed.query or parsed.fragment
                or not parsed.hostname or (parsed.scheme != "https" and not local)):
            raise workbench.Refused("workflow_https_server_and_token_required")
        self.server, self.workspace, self.token = server.rstrip("/"), workspace, token

    def call(self, path, body=None):
        request = urllib.request.Request(self.server + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + self.token, "X-CC-Workspace": self.workspace, "Content-Type": "application/json"})
        try:
            return json.loads(eval_net.fetch(request, timeout=30, max_bytes=4 << 20))
        except Exception:
            raise workbench.Refused("workflow_application_request_failed") from None

    def replay(self, workflow, version, experiment, *, arm="candidate", trial=0):
        workflow, version, experiment = (str(uuid.UUID(v)) for v in (workflow, version, experiment))
        return self.call(f"/api/workbench/workflows/{workflow}/versions/{version}/experiments/{experiment}/replay", {"arm":arm,"trial":trial})

    def release_evidence(self, workflow, version, sources, criteria=None):
        workflow, version = str(uuid.UUID(workflow)), str(uuid.UUID(version))
        return self.call(f"/api/workbench/workflows/{workflow}/versions/{version}/release-evidence", {"sources":sources,"criteria":criteria or {}})


def run_version(server, workspace, workflow, version, secret, *, allow_content=False, allow_model_calls=False, client=None, transport=None):
    workbench.local_content_gate(allow_content, workspace)
    if not allow_model_calls:
        raise workbench.Refused("explicit_model_calls_opt_in_required")
    workflow, version = str(uuid.UUID(workflow)), str(uuid.UUID(version))
    client = client or Client(server, workspace, os.environ.get("CC_WORKFLOW_TOKEN", ""))
    base = f"/api/workbench/workflows/{workflow}/versions/{version}"
    revision = client.call(base + "?content=1")
    if (revision.get("version_id") != version or revision.get("workflow_id") != workflow
            or revision.get("workspace_id") != workspace or not revision.get("reviewer_ref")
            or not isinstance(revision.get("digest"), str) or len(revision["digest"]) != 64):
        raise workbench.Refused("workflow_approved_revision_required")
    case = revision.get("snapshot", {}).get("case")
    if not case or case.get("workspace") != workspace:
        raise workbench.Refused("workflow_supported_case_required")
    local_review = workbench.native("review", secret, case=case, reviewer="app_" + revision["reviewer_ref"][:64])
    report = workbench.experiment(case, local_review, secret, allow_content=True, allow_model_calls=True,
                                 api_key=os.environ.get("CC_WORKBENCH_API_KEY", ""), transport=transport, record_transcript=True)
    report["workflow_reference"] = {"workflow_id": workflow, "version_id": version, "digest": revision["digest"]}
    report["limits"] = [v for v in report["limits"] if not v.startswith("local reviewer")]
    report["limits"].append("application revision approval checked; uploaded execution remains operator supplied")
    stored = client.call(base + "/experiments", {"digest": revision["digest"], "report": report})
    return {"summary": report["summary"], "workflow_reference": report["workflow_reference"], "stored": stored}
