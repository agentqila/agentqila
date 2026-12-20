"""Slice 6 (ten-minute setup): the release wheel matrix, the PR wheel workflow, and the PyPI publish job are what the plan
says. Parses the workflow files; nothing is built or run."""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
SHA_USE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _text(name):
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def _uses(doc):
    out = []
    for job in doc["jobs"].values():
        if "uses" in job:
            out.append(job["uses"])
        for step in job.get("steps", []):
            if "uses" in step:
                out.append(step["uses"])
    return out


def _matrix_rows(doc, job):
    return doc["jobs"][job]["strategy"]["matrix"]["include"]


def test_release_matrix_covers_targets():
    rows = _matrix_rows(_load("release.yml"), "wheels")
    got = {(r["os"], r["target"]) for r in rows}
    assert any(t.startswith("x86_64") and "linux" in r["name"] for r in rows for t in [r["target"]]), got
    linux = {r["target"]: r for r in rows if r["name"].startswith("linux")}
    assert set(linux) == {"x86_64", "aarch64"}, linux
    for r in linux.values():
        assert r["manylinux"] == "2_28"
    assert linux["aarch64"]["os"].endswith("-arm"), "aarch64 wheels are built natively on an arm runner"
    mac = {r["target"] for r in rows if r["name"].startswith("macos")}
    assert mac == {"aarch64-apple-darwin", "x86_64-apple-darwin"}
    win = [r for r in rows if r["name"].startswith("windows")]
    assert [r["target"] for r in win] == ["x86_64-pc-windows-msvc"]
    assert len(rows) == 5


def test_release_matrix_builds_every_interpreter_or_an_abi3_wheel():
    """abi3 is not feasible today (decision recorded in the workflow): each target builds cp39..cp313."""
    text = _text("release.yml")
    doc = _load("release.yml")
    for r in _matrix_rows(doc, "wheels"):
        args = r["args"]
        if "abi3" in args:
            continue
        if r["name"].startswith("linux"):
            for v in ("3.9", "3.10", "3.11", "3.12", "3.13"):
                assert f"python{v}" in args, (r["name"], v)
        else:
            assert "--find-interpreter" in args, r["name"]
    assert "abi3" in text and "to_str" in text, "the abi3 decision and its reason are recorded next to the matrix"
    setup = [s for s in doc["jobs"]["wheels"]["steps"] if str(s.get("uses", "")).startswith("actions/setup-python")][0]
    for v in ("3.9", "3.10", "3.11", "3.12", "3.13"):
        assert v in setup["with"]["python-version"]


def test_release_assemble_installs_one_linux_wheel():
    """Two manylinux wheels (x86_64, aarch64) exist per interpreter; the SBOM step must name the x86_64 one."""
    text = _text("release.yml")
    assert re.search(r"cp313-cp313-manylinux\S*x86_64\S*\.whl", text)


def test_wheels_workflow_has_no_publish_step():
    text = _text("wheels.yml").lower()
    doc = _load("wheels.yml")
    for needle in ("gh-action-pypi-publish", "twine", "pypi.org", "id-token", "gh release", "npm publish", "maturin publish", "upload-release"):
        assert needle not in text, needle
    assert doc["permissions"] == {"contents": "read"}
    trig = doc.get(True) or doc.get("on")
    assert "push" not in trig or "tags" not in trig["push"], "the PR workflow never runs on a tag"
    paths = trig["pull_request"]["paths"]
    assert any(p.startswith("crates/") for p in paths) and any(p.startswith("python/") for p in paths)


def test_wheels_workflow_pins_actions_by_sha():
    for name in ("wheels.yml", "release.yml"):
        uses = _uses(_load(name))
        assert uses
        for u in uses:
            if u.startswith("./"):
                continue
            assert SHA_USE.match(u.split(" ")[0]), (name, u)
    # the same pins as release.yml, so one bump covers both
    rel = {u.split("@")[0]: u for u in _uses(_load("release.yml"))}
    for u in _uses(_load("wheels.yml")):
        assert rel.get(u.split("@")[0], u) == u, u


def test_wheels_workflow_builds_the_matrix_and_smokes_it():
    doc = _load("wheels.yml")
    assert {r["name"] for r in _matrix_rows(doc, "wheels")} == {r["name"] for r in _matrix_rows(_load("release.yml"), "wheels")}
    text = _text("wheels.yml")
    assert "python python/build_wheel.py --stage-only" in text
    assert "scripts/wheel_smoke.py" in text
    assert "smoke" in doc["jobs"] and "wheels" in doc["jobs"]["smoke"]["needs"]
    assert "actions/upload-artifact" in text


def test_publish_job_uses_oidc_and_tag_only():
    doc = _load("release.yml")
    job = doc["jobs"]["publish"]
    assert job["permissions"]["id-token"] == "write"
    assert job["environment"] == "pypi" or job["environment"].get("name") == "pypi"
    assert "startsWith(github.ref, 'refs/tags/v')" in job["if"]
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    pub = [u for u in uses if u.startswith("pypa/gh-action-pypi-publish@")]
    assert len(pub) == 1 and SHA_USE.match(pub[0].split(" ")[0])
    step = [s for s in job["steps"] if s.get("uses", "").startswith("pypa/")][0]
    assert "password" not in (step.get("with") or {}), "OIDC trusted publishing: no stored token"
    assert "secrets.PYPI" not in _text("release.yml")
    # publishes only after every build and the checksum assembly; the only job with id-token
    assert set(job["needs"]) >= {"wheels", "sdist", "assemble"}
    for name, other in doc["jobs"].items():
        if name != "publish":
            assert "id-token" not in (other.get("permissions") or {}), name
    assert "tags" in (doc.get(True) or doc.get("on"))["push"]


def test_releasing_doc_lists_the_trusted_publisher_steps():
    text = (ROOT / "docs" / "releasing.md").read_text(encoding="utf-8")
    assert "PyPI trusted publisher" in text
    for needle in ("agentqila", "release.yml", "pypi", "required reviewer", "TestPyPI"):
        assert needle in text, needle


@pytest.mark.parametrize("name", ["release.yml", "wheels.yml"])
def test_workflows_use_lf_endings(name):
    assert b"\r\n" not in (WORKFLOWS / name).read_bytes()


def _extra(name):
    text = (ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r"^%s = \[(.*?)\]$" % re.escape(name), text, re.M | re.S)
    assert m, name
    return re.findall(r'"([^"]+)"', m.group(1))


def test_base_install_is_one_small_dependency():
    text = (ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^dependencies = \["pyyaml>=6.0"\]$', text, re.M)


def test_local_extra_pulls_only_what_quickstart_needs():
    """Quickstart runs the dashboard (fastapi, uvicorn), its database driver and an embedded Postgres, against a scripted
    provider. The Anthropic SDK (about 40 MB installed, with its HTTP stack) is only for the embedded `aq demo`, which names
    it (`pip install anthropic`) when absent."""
    names = {re.split(r"[<>=\[ ]", d)[0] for d in _extra("local")}
    assert names == {"fastapi", "uvicorn", "psycopg", "psycopg_pool", "pgserver"}, names
