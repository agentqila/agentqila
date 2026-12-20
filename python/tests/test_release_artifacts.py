"""Release checksums and SBOMs (scripts/release_artifacts.py): the sha256sum format, a Rust SBOM from Cargo.lock
with no tool, npm SBOMs, and optional tools that are skipped (never an error) when missing."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("release_artifacts", ROOT / "scripts" / "release_artifacts.py")
ra = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ra)


def test_checksums_use_the_sha256sum_format_sorted_and_skip_themselves(tmp_path):
    (tmp_path / "b.whl").write_bytes(b"wheel")
    (tmp_path / "sbom").mkdir()
    (tmp_path / "sbom" / "a.json").write_bytes(b"{}")
    out = ra.write_checksums(tmp_path)
    ra.write_checksums(tmp_path)  # a second run does not list SHA256SUMS itself
    assert out.read_text(encoding="utf-8") == (f"{hashlib.sha256(b'wheel').hexdigest()}  b.whl\n"
                                               f"{hashlib.sha256(b'{}').hexdigest()}  sbom/a.json\n")


def test_the_rust_sbom_lists_every_locked_package_with_purl_and_checksum():
    bom = ra.cargo_sbom(ROOT, "0.2.0-alpha.1")
    assert bom["bomFormat"] == "CycloneDX" and bom["specVersion"] == "1.5"
    names = {c["name"]: c for c in bom["components"]}
    assert "cc-catalog" not in names or names["cc-catalog"]["properties"] == [{"name": "cc:local", "value": "true"}]
    serde = next(c for c in bom["components"] if c["name"] == "serde")
    assert serde["purl"].startswith("pkg:cargo/serde@") and serde["hashes"][0]["alg"] == "SHA-256"
    assert bom["metadata"]["component"]["version"] == "0.2.0-alpha.1"


def test_missing_tools_are_skipped_and_reported(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"bomFormat": "CycloneDX"}))

    res = ra.make_sboms(ROOT, tmp_path, "0.2.0-alpha.1", which=lambda n: "npm" if n == "npm" else None, run=run)
    assert sorted(p.name for p in res["written"]) == ["npm-dashboard.cdx.json", "npm-sdk-nodejs.cdx.json",
                                                      "rust.cdx.json"]
    assert res["skipped"] == ["python: cyclonedx-py not installed (optional: pip install cyclonedx-bom)"]
    assert all(c[1:] == ["sbom", "--package-lock-only", "--sbom-format", "cyclonedx"] for c in calls)
    none = ra.make_sboms(ROOT, tmp_path / "n", "0.2.0-alpha.1", which=lambda n: None, run=run)
    assert [p.name for p in none["written"]] == ["rust.cdx.json"] and len(none["skipped"]) == 3


def test_tool_failures_are_skips_and_leave_no_partial_file(tmp_path):
    import subprocess

    def boom(argv, **kw):
        if "environment" in argv:
            Path(argv[argv.index("--outfile") + 1]).write_text("partial", encoding="utf-8")
            raise subprocess.TimeoutExpired(argv, 300)
        raise OSError("no such working directory")

    res = ra.make_sboms(ROOT, tmp_path, "0.2.0-alpha.1", which=lambda n: n, run=boom)
    assert [p.name for p in res["written"]] == ["rust.cdx.json"] and len(res["skipped"]) == 3
    assert not (tmp_path / "python.cdx.json").exists()

    def bad(argv, **kw):
        if "environment" in argv:
            Path(argv[argv.index("--outfile") + 1]).write_text("partial", encoding="utf-8")
        return SimpleNamespace(returncode=1, stdout="")

    res = ra.make_sboms(ROOT, tmp_path / "b", "0.2.0-alpha.1", which=lambda n: n, run=bad)
    assert [p.name for p in res["written"]] == ["rust.cdx.json"] and len(res["skipped"]) == 3
    assert not (tmp_path / "b" / "python.cdx.json").exists()
