"""One application version everywhere.

The single source of truth is `[workspace.package] version` in the root Cargo.toml (SemVer, prereleases allowed:
`0.2.0-alpha.1`). Every other place must agree:

- every workspace member's Cargo.toml says `version.workspace = true`;
- crates/cc-server/Cargo.toml (its own workspace), and every local (path) package in both Cargo.lock files;
- python/context_compiler/_version.py (`VERSION`; Python wheels carry the PEP 440 form, `0.2.0a1`, from maturin);
- dashboard/package.json and sdk/nodejs/package.json, and both package-lock.json files (top level and `""`);
- CHANGELOG.md has a `## [<version>]` heading.

Usage:
    python scripts/check_versions.py            # exit 0 when consistent, 1 and one line per problem otherwise
    python scripts/check_versions.py --set 0.2.0-alpha.1   # write the version everywhere, then check
Standard library only (Python 3.11+ for tomllib)."""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:alpha|beta|rc)\.(?:0|[1-9]\d*)))?$")
PEP440_TAGS = {"alpha": "a", "beta": "b", "rc": "rc"}
PACKAGE_JSONS = ("dashboard/package.json", "sdk/nodejs/package.json")
PACKAGE_LOCKS = ("dashboard/package-lock.json", "sdk/nodejs/package-lock.json")
STANDALONE_CRATES = ("crates/cc-server/Cargo.toml",)
#: Lock files whose local (path) packages, the entries without a `source`, carry the application version.
CARGO_LOCKS = ("Cargo.lock", "crates/cc-server/Cargo.lock")
VERSION_PY = "python/context_compiler/_version.py"
CHANGELOG = "CHANGELOG.md"


def pep440(version: str) -> str:
    """`0.2.0-alpha.1` -> `0.2.0a1`, `1.0.0-rc.2` -> `1.0.0rc2`, `1.0.0` -> `1.0.0`. ValueError otherwise."""
    m = SEMVER.match(version)
    if not m:
        raise ValueError(f"not a release version (X.Y.Z or X.Y.Z-alpha|beta|rc.N): {version!r}")
    base = ".".join(m.group(i) for i in (1, 2, 3))
    if not m.group(4):
        return base
    tag, n = m.group(4).split(".")
    return f"{base}{PEP440_TAGS[tag]}{n}"


def workspace(root: Path) -> tuple[str, list]:
    data = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
    return data["workspace"]["package"]["version"], list(data["workspace"]["members"])


def member_names(root: Path, members: list) -> list:
    return [tomllib.loads((root / m / "Cargo.toml").read_text(encoding="utf-8"))["package"]["name"] for m in members]


def problems(root: Path = ROOT) -> list:
    """Every place that disagrees with the workspace version, one line each ([] when consistent)."""
    out = []
    version, members = workspace(root)
    try:
        pep440(version)
    except ValueError as e:
        out.append(f"Cargo.toml: {e}")
    for m in members:
        pkg = tomllib.loads((root / m / "Cargo.toml").read_text(encoding="utf-8"))["package"]
        if pkg.get("version") != {"workspace": True}:
            out.append(f"{m}/Cargo.toml: version must be `version.workspace = true` (found {pkg.get('version')!r})")
    for rel in STANDALONE_CRATES:
        got = tomllib.loads((root / rel).read_text(encoding="utf-8"))["package"]["version"]
        if got != version:
            out.append(f"{rel}: {got} != {version}")
    for rel in CARGO_LOCKS:
        lock = tomllib.loads((root / rel).read_text(encoding="utf-8"))
        for p in lock.get("package", []):
            if "source" not in p and p["version"] != version:
                out.append(f"{rel}: {p['name']} {p['version']} != {version} (run with --set)")
    m = re.search(r'^VERSION = "([^"]*)"$', (root / VERSION_PY).read_text(encoding="utf-8"), re.M)
    if not m or m.group(1) != version:
        out.append(f"{VERSION_PY}: {m.group(1) if m else 'no VERSION line'} != {version}")
    for rel in PACKAGE_JSONS:
        got = json.loads((root / rel).read_text(encoding="utf-8")).get("version")
        if got != version:
            out.append(f"{rel}: {got} != {version}")
    for rel in PACKAGE_LOCKS:
        lk = json.loads((root / rel).read_text(encoding="utf-8"))
        for where, got in (("version", lk.get("version")), ('packages[""].version', lk.get("packages", {}).get("", {}).get("version"))):
            if got != version:
                out.append(f"{rel} {where}: {got} != {version}")
    changelog = root / CHANGELOG
    if not changelog.exists() or f"## [{version}]" not in changelog.read_text(encoding="utf-8"):
        out.append(f"{CHANGELOG}: no '## [{version}]' heading")
    return out


def _sub(path: Path, pattern: str, repl: str, *, count: int = 1, flags: int = re.M, required: bool = True) -> None:
    """Regex-replace in place, keeping the file's line endings (read and written with newline="")."""
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    new, n = re.subn(pattern, repl, text, count=count, flags=flags)
    if n == 0 and required:
        raise SystemExit(f"{path}: pattern not found: {pattern}")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(new)


def set_version(root: Path, version: str) -> None:
    """Write `version` to every place problems() reads (the CHANGELOG heading is written by hand)."""
    pep440(version)
    _, members = workspace(root)
    _sub(root / "Cargo.toml", r'(\[workspace\.package\][^\[]*?^version = ")[^"]*(")', rf"\g<1>{version}\g<2>",
         flags=re.M | re.S)
    for m in members:  # only the [package] table's own version line, never a dependency's
        _sub(root / m / "Cargo.toml", r'(\[package\][^\[]*?)^version = "[^"]*"', r"\g<1>version.workspace = true",
             flags=re.M | re.S, required=False)
    for rel in STANDALONE_CRATES:
        _sub(root / rel, r'(\[package\][^\[]*?^version = ")[^"]*(")', rf"\g<1>{version}\g<2>", flags=re.M | re.S)
    for rel in CARGO_LOCKS:
        lock = tomllib.loads((root / rel).read_text(encoding="utf-8"))
        for name in sorted({p["name"] for p in lock.get("package", []) if "source" not in p}):
            _sub(root / rel, rf'(^name = "{re.escape(name)}"\r?\nversion = ")[^"]*(")', rf"\g<1>{version}\g<2>")
    _sub(root / VERSION_PY, r'^VERSION = "[^"]*"', f'VERSION = "{version}"')
    for rel in PACKAGE_JSONS:
        _sub(root / rel, r'^(  "version": ")[^"]*(")', rf"\g<1>{version}\g<2>")
    for rel in PACKAGE_LOCKS:
        _sub(root / rel, r'^(  "version": ")[^"]*(")', rf"\g<1>{version}\g<2>")
        _sub(root / rel, r'^(    "": \{\r?\n(?:      .*\r?\n)*?      "version": ")[^"]*(")', rf"\g<1>{version}\g<2>")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--set", dest="new_version", metavar="VERSION", help="write this version everywhere first")
    args = p.parse_args(argv)
    if args.new_version:
        set_version(args.root, args.new_version)
    found = problems(args.root)
    for line in found:
        print(line)
    if not found:
        print(f"versions consistent: {workspace(args.root)[0]} (Python {pep440(workspace(args.root)[0])})")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
