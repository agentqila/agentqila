#!/usr/bin/env python3
"""Generate the full third-party licence list for a release.

    python scripts/gen_third_party_licenses.py                      # summary + package tables to stdout
    python scripts/gen_third_party_licenses.py --texts --out dist/THIRD-PARTY-LICENSES-FULL.md

What it lists (the code that is redistributed inside the wheel, the Node addon and the container images):

- Rust: every crate the shipped binaries link, from `cargo metadata --locked --offline`. Roots are cc-python (the
  wheel's native extension), cc-wasm (the WASM in the dashboard bundle) and cc-node (the Node addon); normal and
  build dependencies are followed, dev-dependencies are not. All target platforms and all optional features are
  included, so the list is a superset of any one wheel. `--all-crates` lists the whole lock file instead. crates/cc-server is its own workspace
  and is listed from its own lock file.
- npm: every non-dev package in dashboard/package-lock.json (what the minified dashboard bundle is built from). The
  lock file has no licence fields, so licences and texts are read from dashboard/node_modules: run `npm ci` in
  dashboard/ first. A package that is not installed is listed as "not installed".
- Python: the packages pinned in requirements-lock.txt (installed in the container images, not bundled in the
  wheel). Licences are read from the metadata of the packages installed in the running interpreter; a package that
  is not installed is listed as "not installed".

`--texts` appends the licence and notice files found in each package's own directory.

Standard library only (Python 3.9+). Needs `cargo` on PATH and the crates already downloaded (`cargo fetch
--locked`); it makes no network call itself and never rewrites a lock file. Exit 0 = written, 1 = a section could not be
resolved (cargo metadata failed, for example a lock file that is out of date; the section says so in the output),
2 = `--strict` and a package has no licence information.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUST_ROOTS = ("cc-python", "cc-wasm", "cc-node")
TEXT_NAME = re.compile(r"^(licen[sc]e|copying|notice|copyright|unlicense)", re.IGNORECASE)
MAX_TEXT_BYTES = 200_000


def cargo_metadata(manifest: Path) -> dict:
    cmd = ["cargo", "metadata", "--format-version", "1", "--locked", "--offline", "--all-features",
           "--manifest-path", str(manifest)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return json.loads(proc.stdout)


def rust_packages(manifest: Path, roots: tuple[str, ...] | None) -> list[dict]:
    """Third-party crates reachable from `roots` (None = every package in the lock), workspace members left out."""
    meta = cargo_metadata(manifest)
    by_id = {p["id"]: p for p in meta["packages"]}
    members = set(meta["workspace_members"])
    if roots is None:
        keep = set(by_id)
    else:
        nodes = {n["id"]: n for n in meta["resolve"]["nodes"]}
        stack = [i for i in members if by_id[i]["name"] in roots]
        keep = set()
        while stack:
            cur = stack.pop()
            if cur in keep:
                continue
            keep.add(cur)
            for dep in nodes[cur]["deps"]:
                kinds = [k.get("kind") for k in dep.get("dep_kinds", [])] or [None]
                if any(k in (None, "build") for k in kinds):
                    stack.append(dep["pkg"])
    out = []
    for pid in keep - members:
        p = by_id[pid]
        if p.get("source") is None:  # a path dependency: our own code
            continue
        out.append({
            "name": p["name"], "version": p["version"],
            "license": p.get("license") or ("see licence file" if p.get("license_file") else ""),
            "source": p.get("repository") or f"https://crates.io/crates/{p['name']}/{p['version']}",
            "dir": Path(p["manifest_path"]).parent,
        })
    return sorted(out, key=lambda r: (r["name"].lower(), r["version"]))


def npm_packages(project: Path) -> list[dict]:
    lock = json.loads((project / "package-lock.json").read_text(encoding="utf-8"))
    out = []
    for key, entry in lock.get("packages", {}).items():
        if not key.startswith("node_modules/") or entry.get("dev"):
            continue
        name = key.rsplit("node_modules/", 1)[1]
        pkg_dir = project / key
        lic = entry.get("license", "")
        source = entry.get("resolved", "")
        manifest = pkg_dir / "package.json"
        if manifest.is_file():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            raw = data.get("license") or data.get("licenses") or lic
            if isinstance(raw, dict):
                raw = raw.get("type", "")
            if isinstance(raw, list):
                raw = " OR ".join(str(x.get("type", "") if isinstance(x, dict) else x) for x in raw)
            lic = str(raw or "")
            repo = data.get("repository")
            repo = repo.get("url", "") if isinstance(repo, dict) else (repo or "")
            source = repo or source
        elif not lic:
            lic = "not installed"
        out.append({"name": name, "version": entry.get("version", ""), "license": lic, "source": source,
                    "dir": pkg_dir if pkg_dir.is_dir() else None})
    return sorted(out, key=lambda r: (r["name"].lower(), r["version"]))


def python_packages(lock: Path) -> list[dict]:
    from importlib import metadata

    out = []
    for line in lock.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", line)
        if not m:
            continue
        name, version = m.group(1), m.group(2)
        lic, source = "not installed", f"https://pypi.org/project/{name}/{version}/"
        try:
            md = metadata.metadata(name)
        except metadata.PackageNotFoundError:
            md = None
        if md is not None:
            classifiers = [c.split("::")[-1].strip() for c in md.get_all("Classifier") or [] if c.startswith("License ::")]
            lic = md.get("License-Expression") or "; ".join(classifiers) or (md.get("License") or "").splitlines()[0:1]
            lic = lic[0] if isinstance(lic, list) and lic else (lic or "")
            installed = md.get("Version", "")
            if installed != version:
                lic = f"{lic} (read from installed {installed})"
        out.append({"name": name, "version": version, "license": str(lic), "source": source, "dir": None})
    return sorted(out, key=lambda r: r["name"].lower())


def licence_texts(pkg_dir: Path | None) -> list[tuple[str, str]]:
    if pkg_dir is None or not pkg_dir.is_dir():
        return []
    found = []
    for f in sorted(pkg_dir.iterdir()):
        if f.is_file() and TEXT_NAME.match(f.name) and f.stat().st_size <= MAX_TEXT_BYTES:
            found.append((f.name, f.read_text(encoding="utf-8", errors="replace").strip()))
    return found


def render(sections: list[tuple[str, str, list[dict]]], texts: bool) -> tuple[str, int]:
    lines = ["# Third-party licences: full generated list", "",
             "Generated by `scripts/gen_third_party_licenses.py`. Do not edit by hand. See `THIRD-PARTY-LICENSES.md`",
             "for what is redistributed and why.", ""]
    missing = 0
    for title, note, rows in sections:
        counts: dict[str, int] = defaultdict(int)
        for r in rows:
            counts[r["license"] or "UNKNOWN"] += 1
        lines += [f"## {title}", "", note, "", f"{len(rows)} packages.", "", "| Licence | Packages |", "|---|---:|"]
        lines += [f"| {lic} | {n} |" for lic, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        lines += ["", "| Package | Version | Licence | Source |", "|---|---|---|---|"]
        for r in rows:
            if not r["license"] or r["license"] == "not installed":
                missing += 1
            lines.append(f"| {r['name']} | {r['version']} | {r['license'] or 'UNKNOWN'} | {r['source']} |")
        lines.append("")
        if texts:
            lines += [f"### {title}: licence texts", ""]
            for r in rows:
                for fname, body in licence_texts(r["dir"]):
                    fence = "````" if "```" in body else "```"
                    lines += [f"#### {r['name']} {r['version']}: {fname}", "", fence + "text", body, fence, ""]
    return "\n".join(lines) + "\n", missing


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", help="write here instead of stdout")
    ap.add_argument("--texts", action="store_true", help="append each package's licence and notice files")
    ap.add_argument("--all-crates", action="store_true", help="every crate in Cargo.lock, not only what the shipped binaries link")
    ap.add_argument("--skip", action="append", default=[], choices=["rust", "server", "npm", "python"])
    ap.add_argument("--strict", action="store_true", help="exit 2 when a package has no licence information")
    args = ap.parse_args(argv)

    sections: list[tuple[str, str, list[dict]]] = []
    failed = 0

    def rust_section(title: str, note: str, manifest: Path, roots: tuple[str, ...] | None) -> None:
        nonlocal failed
        try:
            sections.append((title, note, rust_packages(manifest, roots)))
        except RuntimeError as exc:
            failed += 1
            print(f"{title}: cargo metadata failed", exc, sep="\n", file=sys.stderr)
            sections.append((title, note + " NOT RESOLVED: `cargo metadata --locked --offline` failed; this section is empty.", []))

    if "rust" not in args.skip:
        roots = None if args.all_crates else RUST_ROOTS
        scope = "every crate in Cargo.lock" if roots is None else "crates linked by " + ", ".join(RUST_ROOTS)
        rust_section("Rust crates (workspace)", f"Scope: {scope}; all target platforms and features.", ROOT / "Cargo.toml", roots)
    if "server" not in args.skip:
        rust_section("Rust crates (crates/cc-server)", "Scope: every third-party crate in crates/cc-server/Cargo.lock.",
                     ROOT / "crates" / "cc-server" / "Cargo.toml", None)
    if "npm" not in args.skip:
        sections.append(("npm packages (dashboard bundle)", "Scope: non-dev packages in dashboard/package-lock.json.",
                         npm_packages(ROOT / "dashboard")))
    if "python" not in args.skip:
        sections.append(("Python packages (container images)", "Scope: requirements-lock.txt.",
                         python_packages(ROOT / "requirements-lock.txt")))

    text, missing = render(sections, args.texts)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        total = sum(len(rows) for _, _, rows in sections)
        print(f"wrote {out}: {total} packages, {missing} without licence information")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(text)
    if failed:
        return 1
    return 2 if (args.strict and missing) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
