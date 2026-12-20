"""Release artifacts: SHA-256 checksums for a dist directory, and CycloneDX SBOMs.

Usage:
    python scripts/release_artifacts.py --dist dist            # dist/SHA256SUMS
    python scripts/release_artifacts.py --dist dist --sbom     # also dist/sbom/*.cdx.json, then the checksums

SBOMs:
- Rust: built here from Cargo.lock (CycloneDX 1.5 JSON, one component per locked package with a pkg:cargo purl and
  the registry checksum); no tool needed.
- Node: `npm sbom --package-lock-only --sbom-format cyclonedx` for dashboard/ and sdk/nodejs/ (npm 9.5 or later).
- Python: `cyclonedx-py environment` when the optional tool is installed (`pip install cyclonedx-bom`); skipped
  otherwise. A skipped SBOM is reported, never an error.
SHA256SUMS uses the format `sha256sum -c` reads ("<hex>  <relative path>", sorted). Standard library only."""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
NPM_PROJECTS = ("dashboard", "sdk/nodejs")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_checksums(dist: Path) -> Path:
    """dist/SHA256SUMS over every file below dist (itself excluded), sorted by path, forward slashes."""
    out = dist / "SHA256SUMS"
    files = sorted(p for p in dist.rglob("*") if p.is_file() and p != out)
    lines = [f"{sha256_file(p)}  {p.relative_to(dist).as_posix()}" for p in files]
    out.write_text("".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")
    return out


def cargo_sbom(root: Path, version: str) -> dict:
    """CycloneDX 1.5 JSON for every package in Cargo.lock."""
    lock = tomllib.loads((root / "Cargo.lock").read_text(encoding="utf-8"))
    components = []
    for p in sorted(lock.get("package", []), key=lambda p: (p["name"], p["version"])):
        c = {"type": "library", "name": p["name"], "version": p["version"],
             "purl": f"pkg:cargo/{p['name']}@{p['version']}", "bom-ref": f"{p['name']}@{p['version']}"}
        if p.get("checksum"):
            c["hashes"] = [{"alg": "SHA-256", "content": p["checksum"]}]
        if "source" not in p:
            c["properties"] = [{"name": "cc:local", "value": "true"}]
        components.append(c)
    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "serialNumber": f"urn:uuid:{uuid.uuid4()}", "version": 1,
            "metadata": {"timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "component": {"type": "application", "name": "context-compiler", "version": version}},
            "components": components}


def make_sboms(root: Path, out_dir: Path, version: str, which: Callable[[str], Optional[str]] = shutil.which,
               run: Callable = subprocess.run) -> dict:
    """Write every SBOM that can be made here. {"written": [paths], "skipped": ["name: reason"]}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written, skipped = [], []
    rust = out_dir / "rust.cdx.json"
    rust.write_text(json.dumps(cargo_sbom(root, version), indent=2) + "\n", encoding="utf-8", newline="\n")
    written.append(rust)
    npm = which("npm")
    for rel in NPM_PROJECTS:
        target = out_dir / f"npm-{rel.replace('/', '-')}.cdx.json"
        if not npm:
            skipped.append(f"{rel}: npm not found")
            continue
        try:
            r = run([npm, "sbom", "--package-lock-only", "--sbom-format", "cyclonedx"], cwd=root / rel,
                    capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as e:
            skipped.append(f"{rel}: npm sbom could not run ({type(e).__name__})")
            continue
        if r.returncode != 0:
            skipped.append(f"{rel}: npm sbom failed (npm 9.5 or later is needed)")
            continue
        target.write_text(r.stdout, encoding="utf-8", newline="\n")
        written.append(target)
    tool = which("cyclonedx-py")
    if not tool:
        skipped.append("python: cyclonedx-py not installed (optional: pip install cyclonedx-bom)")
    else:
        target = out_dir / "python.cdx.json"
        try:
            r = run([tool, "environment", "--output-format", "JSON", "--outfile", str(target)], cwd=root,
                    capture_output=True, text=True, timeout=300)
            ok, why = r.returncode == 0, "cyclonedx-py failed"
        except (OSError, subprocess.SubprocessError) as e:
            ok, why = False, f"cyclonedx-py could not run ({type(e).__name__})"
        if ok:
            written.append(target)
        else:
            target.unlink(missing_ok=True)  # never leave a partial file for SHA256SUMS to list
            skipped.append(f"python: {why}")
    return {"written": written, "skipped": skipped}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Release checksums and SBOMs")
    p.add_argument("--dist", type=Path, default=ROOT / "dist")
    p.add_argument("--sbom", action="store_true", help="also write CycloneDX SBOMs to <dist>/sbom")
    args = p.parse_args(argv)
    args.dist.mkdir(parents=True, exist_ok=True)
    if args.sbom:
        version = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]["package"]["version"]
        res = make_sboms(ROOT, args.dist / "sbom", version)
        for w in res["written"]:
            print(f"sbom: {w}")
        for s in res["skipped"]:
            print(f"sbom skipped: {s}")
    print(f"checksums: {write_checksums(args.dist)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
