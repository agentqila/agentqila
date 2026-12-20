"""deploy/kubernetes (the plain kustomize manifests): invariants a real cluster needs.

The pods mount the Secret `cc-secrets` read-only at /run/secrets. With the service-account token automounted,
the kubelet must also mount it at /var/run/secrets/kubernetes.io/serviceaccount (/var/run is /run in the images),
inside that read-only volume, and runc refuses to start the container (StartError, "read-only file system";
seen on kind 2026-12-18). The pods never call the Kubernetes API, so the token is switched off, as in the chart."""
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2] / "deploy" / "kubernetes"


def _deployments():
    for f in sorted(ROOT.glob("*.yaml")):
        for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
            if isinstance(doc, dict) and doc.get("kind") == "Deployment":
                yield f.name, doc


def test_there_are_three_deployments():
    assert sorted(d["metadata"]["name"] for _, d in _deployments()) == ["dashboard", "dashboard-live", "proxy"]


@pytest.mark.parametrize("name,doc", list(_deployments()), ids=lambda v: v if isinstance(v, str) else "")
def test_no_service_account_token_under_the_secrets_mount(name, doc):
    spec = doc["spec"]["template"]["spec"]
    mounts = [m["mountPath"] for c in spec["containers"] for m in c.get("volumeMounts", [])]
    assert "/run/secrets" in mounts
    assert spec.get("automountServiceAccountToken") is False, name
