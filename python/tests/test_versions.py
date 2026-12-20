"""One application version everywhere (scripts/check_versions.py): the repository is consistent, every kind of
drift is reported, and --set writes every place without touching dependency versions or line endings."""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_versions", ROOT / "scripts" / "check_versions.py")
cv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cv)


def _copy(tmp_path: Path) -> Path:
    """The files check_versions reads, copied (with the members' Cargo.toml) into a scratch tree."""
    _, members = cv.workspace(ROOT)
    rels = ["Cargo.toml", "Cargo.lock", cv.VERSION_PY, cv.CHANGELOG, *cv.PACKAGE_JSONS, *cv.PACKAGE_LOCKS,
            *cv.STANDALONE_CRATES, *cv.CARGO_LOCKS, *(f"{m}/Cargo.toml" for m in members)]
    for rel in rels:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, tmp_path / rel)
    return tmp_path


def test_the_repository_is_consistent():
    assert cv.problems(ROOT) == []


@pytest.mark.parametrize("semver,python", [("0.2.0-alpha.1", "0.2.0a1"), ("1.0.0-beta.3", "1.0.0b3"),
                                           ("1.0.0-rc.2", "1.0.0rc2"), ("1.2.3", "1.2.3")])
def test_semver_maps_to_pep440(semver, python):
    assert cv.pep440(semver) == python


@pytest.mark.parametrize("bad", ["0.2", "0.2.0-alpha", "0.2.0-dev.1", "v0.2.0", "01.2.0"])
def test_non_release_versions_are_refused(bad):
    with pytest.raises(ValueError):
        cv.pep440(bad)


def test_every_kind_of_drift_is_reported(tmp_path):
    root = _copy(tmp_path)
    version = cv.workspace(root)[0]
    (root / "dashboard/package.json").write_text(
        (root / "dashboard/package.json").read_text(encoding="utf-8").replace(f'"version": "{version}"',
                                                                              '"version": "9.9.9"', 1),
        encoding="utf-8")
    vp = root / cv.VERSION_PY
    vp.write_text(vp.read_text(encoding="utf-8").replace(version, "9.9.9"), encoding="utf-8")
    member = root / "crates/cc-rules/Cargo.toml"
    member.write_text(member.read_text(encoding="utf-8").replace("version.workspace = true", 'version = "9.9.9"', 1),
                      encoding="utf-8")
    (root / cv.CHANGELOG).write_text("# Changelog\n", encoding="utf-8")
    found = "\n".join(cv.problems(root))
    for where in ("dashboard/package.json", cv.VERSION_PY, "crates/cc-rules/Cargo.toml", cv.CHANGELOG):
        assert where in found, found


def test_set_writes_every_place_and_keeps_dependency_versions_and_line_endings(tmp_path):
    root = _copy(tmp_path)
    jev = root / "crates/cc-jev/Cargo.toml"
    deps_before = [l for l in jev.read_text(encoding="utf-8").splitlines() if l.startswith("version = ")]
    lock = root / "dashboard/package-lock.json"
    crlf = lock.read_bytes().count(b"\r\n")
    cv.set_version(root, "0.3.0-alpha.2")
    (root / cv.CHANGELOG).write_text("# Changelog\n\n## [0.3.0-alpha.2]\n", encoding="utf-8")
    assert cv.problems(root) == []
    assert [l for l in jev.read_text(encoding="utf-8").splitlines() if l.startswith("version = ")] == deps_before
    assert lock.read_bytes().count(b"\r\n") == crlf
    assert cv.main(["--root", str(root)]) == 0
