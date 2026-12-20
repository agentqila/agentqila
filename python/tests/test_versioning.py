"""The running version: package vs native core, the build commit, and every surface that shows them."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from context_compiler import _core, versioning
from context_compiler._version import VERSION

ROOT = Path(__file__).resolve().parents[2]


def _module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_loaded_core_is_the_version_this_package_expects():
    i = versioning.info()
    assert i == {"version": VERSION, "python_version": versioning.pep440(VERSION), "core": _core.__version__,
                 "commit": _core.BUILD_COMMIT, "match": True}
    assert re.fullmatch(r"[0-9a-f]{12}(-dirty)?|unknown", _core.BUILD_COMMIT)


def test_a_mismatch_is_loud_and_refused_when_strict(monkeypatch, caplog, capsys):
    monkeypatch.setattr(_core, "__version__", "0.0.1")
    monkeypatch.setattr(versioning, "_warned", False)
    with caplog.at_level("ERROR", logger="context_compiler.versioning"):
        assert versioning.check(strict=False)["match"] is False
        assert versioning.check(strict=False)["match"] is False
    assert sum("Rebuild it" in r.message for r in caplog.records) == 2
    assert capsys.readouterr().err.count("***") == 2  # one banner (opening and closing stars), not two
    with pytest.raises(ImportError, match="loaded a native core built as 0.0.1"):
        versioning.check(strict=True)
    monkeypatch.setenv(versioning.STRICT_ENV, "1")
    with pytest.raises(ImportError):
        versioning.check()
    assert "MISMATCH" in versioning.describe()


@pytest.mark.parametrize("semver", ["0.2.0-alpha.1", "1.0.0-beta.3", "1.0.0-rc.2", "1.2.3"])
def test_pep440_agrees_with_the_check_script(semver):
    cv = _module(ROOT / "scripts" / "check_versions.py", "check_versions_parity")
    assert versioning.pep440(semver) == cv.pep440(semver)


def test_the_build_commit_comes_from_git(tmp_path):
    dev = _module(ROOT / "python" / "dev_build_core.py", "dev_build_core_test")
    assert re.fullmatch(r"[0-9a-f]{12}(-dirty)?|unknown", dev.build_commit())
    assert dev.build_commit(tmp_path) == "unknown"  # not a git checkout
