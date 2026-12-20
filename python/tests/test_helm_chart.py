"""Render deploy/helm/agentqila with the real `helm` binary for several value sets and check the invariants the
deployment relies on (docs/deployment/kubernetes-audit.md). Skips when helm is not installed (HELM_BIN or PATH).
No cluster is needed: `helm lint` and `helm template` only."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "agentqila"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")

pytestmark = pytest.mark.skipif(not HELM, reason="helm not installed (set HELM_BIN or put helm on PATH)")

BASE = ["--set", "image.tag=test", "--set", "config.trustedProxies={10.244.0.0/16}"]

COMBOS = {
    "minimal": ["--set", "persistence.enabled=false", "--set", "proxy.replicas=1", "--set", "dashboard.replicas=1",
                "--set", "autoscaling.enabled=false", "--set", "dashboardLive.enabled=false"],
    "ha": ["--set", "autoscaling.minReplicas=3", "--set", "autoscaling.maxReplicas=8", "--set", "dashboard.replicas=3",
           "--set", "persistence.storageClassName=efs"],
    "ingress_tls": ["--set", "ingress.enabled=true", "--set", "ingress.className=nginx",
                    "--set", "ingress.proxyHost=cc-proxy.example.com",
                    "--set", "ingress.tls[0].secretName=cc-tls", "--set", "ingress.tls[0].hosts[0]=cc.example.com"],
    "existing_secret": ["--set", "secrets.existingSecret=my-aq-secrets", "--set", "secrets.keys.dsn=database_url",
                        "--set", "secrets.metricsTokenSecret=aq-metrics"],
    "external_secret": ["--set", "secrets.externalSecret.enabled=true",
                        "--set", "secrets.externalSecret.secretStoreRef.name=vault"]
                       + [a for k in ("cc_dsn", "cc_secret_key", "cc_admin_password", "cc_push_token",
                                      "cc_encryption_key", "cc_vault_key", "cc_single_use_key", "cc_checkpoint_key",
                                      "anthropic_api_key", "openai_api_key")
                          for a in ("--set", f"secrets.externalSecret.remoteKeys.{k}=aq/{k}")],
    "no_hpa": ["--set", "autoscaling.enabled=false", "--set", "proxy.replicas=3"],
    "demo_postgres": ["--set", "demoPostgres.enabled=true"],
}


def _helm(*args, check=True):
    return subprocess.run([HELM, *args], capture_output=True, text=True, check=check, timeout=120)


def _render(extra):
    out = _helm("template", "aq", str(CHART), "--namespace", "aq", *BASE, *extra).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _workloads(docs):
    return [d for d in docs if d["kind"] in ("Deployment", "Job")]


def _containers(d):
    return d["spec"]["template"]["spec"]["containers"]


@pytest.mark.parametrize("combo", sorted(COMBOS))
def test_lint(combo):
    r = _helm("lint", str(CHART), "--strict", *BASE, *COMBOS[combo], check=False)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("combo", sorted(COMBOS))
def test_invariants(combo):
    docs = _render(COMBOS[combo])
    kinds = [d["kind"] for d in docs]
    assert "Secret" not in kinds, "the chart must never create a Secret with values"
    for d in docs:  # no secret material inline: only *_FILE paths and secretKeyRef
        for c in (_containers(d) if d["kind"] in ("Deployment", "Job") else []):
            for e in c.get("env", []):
                if "value" in e and not e["name"].endswith("_FILE"):
                    assert not any(s in e["name"] for s in ("KEY", "TOKEN", "PASSWORD", "DSN")), e
    for d in docs:
        if d["kind"] == "ConfigMap":
            for k in d["data"]:
                assert not any(s in k for s in ("_KEY", "TOKEN", "PASSWORD", "DSN")), k

    for w in _workloads(docs):
        spec = w["spec"]["template"]["spec"]
        assert spec["securityContext"]["runAsNonRoot"] is True, w["metadata"]["name"]
        assert spec.get("automountServiceAccountToken") is False
        for c in spec["containers"]:
            assert c["resources"]["requests"]["cpu"] and c["resources"]["requests"]["memory"]
            assert c["securityContext"]["allowPrivilegeEscalation"] is False
        comp = w["metadata"]["labels"].get("app.kubernetes.io/component")
        if comp == "demo-postgres":
            continue
        c = spec["containers"][0]
        assert c["securityContext"]["readOnlyRootFilesystem"] is True
        if w["kind"] == "Deployment":
            assert {"startupProbe", "livenessProbe", "readinessProbe"} <= set(c), comp

    proxy = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-proxy"))
    pc = _containers(proxy)[0]
    env = {e["name"]: e.get("value") for e in pc["env"]}
    assert env["CC_PROXY_HOST"] not in ("127.0.0.1", "localhost", "", None), "proxy must not bind loopback in a pod"
    assert pc["readinessProbe"]["httpGet"]["path"] == "/__cc_ready"
    assert pc["livenessProbe"]["httpGet"]["path"] == "/__cc_live"
    cm = next(d for d in docs if d["kind"] == "ConfigMap")["data"]
    grace = proxy["spec"]["template"]["spec"]["terminationGracePeriodSeconds"]
    assert grace > int(cm["CC_DRAIN_S"]) + int(cm["CC_DRAIN_INFLIGHT_S"])

    # PDB whenever a service can run more than one replica
    hpa = [d for d in docs if d["kind"] == "HorizontalPodAutoscaler"]
    pdbs = {d["metadata"]["name"] for d in docs if d["kind"] == "PodDisruptionBudget"}
    if hpa or proxy["spec"].get("replicas", 1) > 1:
        assert "aq-agentqila-proxy" in pdbs
    if hpa:
        assert "replicas" not in proxy["spec"], "the HPA owns the replica count"
    dash = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-dashboard"))
    if dash["spec"]["replicas"] > 1:
        assert "aq-agentqila-dashboard" in pdbs
    live = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-dashboard-live")]
    for d in live:
        assert d["spec"]["replicas"] == 1 and d["spec"]["strategy"]["type"] == "Recreate"

    # migration hook: before install/upgrade, and the pods then run no start-up DDL
    jobs = [d for d in docs if d["kind"] == "Job"]
    if combo == "demo_postgres":
        assert not jobs and cm["CC_SCHEMA_AUTO_MIGRATE"] == "1"
    else:
        (job,) = jobs
        ann = job["metadata"]["annotations"]
        assert set(ann["helm.sh/hook"].split(",")) == {"pre-install", "pre-upgrade"}
        assert _containers(job)[0]["command"][-3:] == ["db", "migrate", "--apply"]
        assert cm["CC_SCHEMA_AUTO_MIGRATE"] == "0"
        assert job["spec"]["ttlSecondsAfterFinished"] > 0
        sv = next(v for v in job["spec"]["template"]["spec"]["volumes"] if v["name"] == "secrets")["secret"]
        assert sv["optional"] is True  # a not-yet-synced Secret fails fast with entrypoint.sh's message

    # ExternalSecret is a normal release resource: a hook would be deleted (and its owned Secret collected) on upgrade
    for e in (d for d in docs if d["kind"] == "ExternalSecret"):
        assert not any(k.startswith("helm.sh/hook") for k in (e["metadata"].get("annotations") or {}))
        assert e["spec"]["target"]["name"] == "cc-secrets"
        assert {x["secretKey"] for x in e["spec"]["data"]} >= {"cc_dsn", "cc_secret_key", "cc_encryption_key"}

    for w in _workloads(docs):
        spec = w["spec"]["template"]["spec"]
        assert spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        for c in spec["containers"]:
            assert "ALL" in c["securityContext"]["capabilities"]["drop"]
            for p in ("startupProbe", "livenessProbe", "readinessProbe"):  # loopback-only routes cannot be probes
                path = ((c.get(p) or {}).get("httpGet") or {}).get("path", "")
                assert path not in ("/__cc_status", "/__cc_shutdown", "/__cc_whoami"), (p, path)

    # NetworkPolicy: one per component, ingress only, the service port
    nps = [d for d in docs if d["kind"] == "NetworkPolicy"]
    comps = {d["metadata"]["labels"]["app.kubernetes.io/component"] for d in docs
             if d["kind"] == "Deployment" and d["metadata"]["labels"]["app.kubernetes.io/component"] != "demo-postgres"}
    assert {n["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] for n in nps} == comps
    for n in nps:
        assert n["spec"]["policyTypes"] == ["Ingress"]
        assert all(r["ports"] == [{"port": "http"}] for r in n["spec"]["ingress"])

    # secret wiring: every *_FILE points into /run/secrets at a key the mounted Secret projects
    for w in (d for d in docs if d["kind"] == "Deployment" and "agentqila" in d["metadata"]["name"]
              and not d["metadata"]["name"].endswith("demo-postgres")):
        spec = w["spec"]["template"]["spec"]
        vol = next(v for v in spec["volumes"] if v["name"] == "secrets")["secret"]
        paths = {i["path"] for i in vol["items"]}
        for e in spec["containers"][0]["env"]:
            if e["name"].endswith("_FILE"):
                assert e["value"].startswith("/run/secrets/") and e["value"].rsplit("/", 1)[1] in paths, e

    if combo == "existing_secret":
        assert all(v["secret"]["secretName"] == "my-aq-secrets" for w in _workloads(docs)
                   for v in w["spec"]["template"]["spec"]["volumes"] if v["name"] == "secrets")
        assert {"name": "CC_PROXY_DSN_FILE", "value": "/run/secrets/database_url"} in pc["env"]
        tok = next(e for e in pc["env"] if e["name"] == "CC_PROXY_METRICS_TOKEN")
        assert tok["valueFrom"]["secretKeyRef"] == {"name": "aq-metrics", "key": "token"}
    if combo == "ingress_tls":
        (ing,) = [d for d in docs if d["kind"] == "Ingress"]
        assert ing["spec"]["tls"] == [{"secretName": "cc-tls", "hosts": ["cc.example.com"]}]
        live_paths = {p["path"]: p["backend"]["service"]["name"] for r in ing["spec"]["rules"]
                      for p in r["http"]["paths"]}
        assert live_paths["/api/events"] == "aq-agentqila-dashboard-live"
        assert live_paths["/"] in ("aq-agentqila-dashboard", "aq-agentqila-proxy")
    if combo == "external_secret":
        assert [d for d in docs if d["kind"] == "ExternalSecret"]


def _fails(*extra):
    r = _helm("template", "aq", str(CHART), *BASE, *extra, check=False)
    return r.returncode != 0, r.stderr


def test_ingress_requires_tls():
    bad, err = _fails("--set", "ingress.enabled=true")
    assert bad and "ingress.tls" in err


def test_refuses_shared_keys_without_shared_volume():
    bad, err = _fails("--set", "persistence.enabled=false")
    assert bad and "persistence" in err


@pytest.mark.parametrize("extra", [
    ["--set", "autoscaling.enabled=false", "--set", "proxy.replicas=2"],                        # RWO + replicas > 1
    ["--set", "autoscaling.enabled=true", "--set", "autoscaling.maxReplicas=3"],                # RWO + HPA
    ["--set", "autoscaling.enabled=false", "--set", "proxy.replicas=1", "--set", "dashboard.replicas=2"],
])
def test_refuses_rwo_with_more_than_one_pod(extra):
    bad, err = _fails("--set", "persistence.accessModes={ReadWriteOnce}", *extra)
    assert bad and "ReadWriteMany" in err
    ok, _ = _fails("--set", "persistence.accessModes={ReadWriteOnce}", "--set", "persistence.allowSingleNodeRWO=true",
                   *extra)
    assert not ok


def test_schema_refuses_unknown_top_level_key():
    bad, _ = _fails("--set", "proxyy.replicas=2")
    assert bad


def test_notes_warn_on_short_drain():
    # helm 3.17 renders NOTES.txt only for install/upgrade, which need a cluster; check the template's guard instead
    notes = (CHART / "templates" / "NOTES.txt").read_text()
    assert "lt (int .Values.config.drainInflightSeconds) 600" in notes and "proxy_shutting_down" in notes


def test_requires_trusted_proxies_and_tag():
    r = _helm("template", "aq", str(CHART), "--set", "image.tag=t", check=False)
    assert r.returncode != 0 and "trustedProxies" in r.stderr
    r = _helm("template", "aq", str(CHART), "--set", "config.trustedProxies={10.0.0.0/8}", check=False)
    assert r.returncode != 0 and "image.tag" in r.stderr


def test_schema_refuses_secret_in_extra_env():
    r = _helm("template", "aq", str(CHART), *BASE, "--set", "config.extraEnv.CC_SECRET_KEY=x", check=False)
    assert r.returncode != 0
