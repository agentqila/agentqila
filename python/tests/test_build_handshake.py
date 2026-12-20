"""The build/load handshake: the loaded _core must match this package (API) and the sources on disk (digest)."""
import shutil
import types
from pathlib import Path

import pytest

import context_compiler
from context_compiler import _build, _core

ROOT = Path(_build.source_root() or ".")


def _copy_tree(dst: Path) -> Path:
    """The digest inputs of this repository (root manifests and crates/ without target/) copied to dst."""
    shutil.copy2(ROOT / "Cargo.toml", dst / "Cargo.toml")
    shutil.copy2(ROOT / "Cargo.lock", dst / "Cargo.lock")
    shutil.copytree(ROOT / "crates", dst / "crates", ignore=shutil.ignore_patterns("target", ".*"))
    return dst


def test_the_loaded_core_was_built_from_this_tree():
    info = _core.build_info()
    assert info["core_api"] == _build.CORE_API == _core.CORE_API
    assert info["source_digest"].startswith("s2-")
    assert context_compiler.BUILD["status"] == "match"
    assert _core.source_digest(str(ROOT)) == info["source_digest"]


def test_an_edited_copy_of_the_tree_is_stale_and_an_unedited_one_matches(tmp_path):
    tree = _copy_tree(tmp_path)
    assert _core.build_check(str(tree), _build.CORE_API)["status"] == "match"
    lib = tree / "crates" / "cc-types" / "src" / "lib.rs"
    lib.write_text(lib.read_text(encoding="utf-8") + "\n// edited\n", encoding="utf-8")
    r = _core.build_check(str(tree), _build.CORE_API)
    assert r["status"] == "stale" and r["source"] != r["built"]


def test_a_wrong_binding_api_is_incompatible():
    assert _core.build_check(str(ROOT), _build.CORE_API + 1)["status"] == "incompatible"
    assert _core.build_check(None, _build.CORE_API)["status"] == "no_source"


def test_incompatible_refuses_to_import():
    with pytest.raises(ImportError, match="binding API 3, the package needs 2"):
        _build.enforce({"status": "incompatible", "core_api": 3, "required_api": 2})


def test_a_binary_from_before_the_handshake_is_incompatible(monkeypatch):
    monkeypatch.setattr(context_compiler, "_core", types.SimpleNamespace(__version__="0.0.9"))
    r = _build.run_check()
    assert r["status"] == "incompatible" and "predates" in r["reason"]


def test_stale_warns_loudly_by_default_and_refuses_when_strict(monkeypatch, caplog, capsys):
    stale = {"status": "stale", "built": "s1-a", "source": "s1-b"}
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    monkeypatch.setattr(_build, "_warned", False)
    with caplog.at_level("ERROR", logger="context_compiler.build"):
        assert _build.enforce(stale) is stale
    assert "Rust changes are not active" in caplog.text
    assert "STALE NATIVE EXTENSION" in capsys.readouterr().err
    _build.enforce(stale)
    assert "STALE" not in capsys.readouterr().err  # one banner per process
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    with pytest.raises(ImportError, match="CC_CORE_STRICT=1"):
        _build.enforce(stale)


def test_status_reuses_a_recent_check_and_rechecks_after_the_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(_build, "run_check", lambda: calls.append(1) or {"status": "match"})
    monkeypatch.setattr(_build, "_last", (0.0, None))
    assert _build.status()["status"] == "match" and _build.status()["status"] == "match"
    assert len(calls) == 1
    monkeypatch.setattr(_build, "STATUS_TTL_S", 0.0)
    _build.status()
    assert len(calls) == 2


def test_the_proxy_status_reports_the_core_build(monkeypatch):
    import json
    from proxy_session import Sink, load_proxy, start
    from context_compiler.trace import TraceWriter
    proxy = load_proxy("cc_proxy_build_handshake_test")
    s = start(proxy, monkeypatch, TraceWriter(Sink()))
    try:
        status, body = s.get("/__cc_status")
        assert status == 200
        assert json.loads(body)["core_build"]["status"] == "match"
    finally:
        s.close()


def test_strict_failure_leads_with_the_exact_rebuild_instruction(monkeypatch):
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    with pytest.raises(ImportError) as e:
        _build.enforce({"status": "stale", "built": "s2-a", "source": "s2-b"})
    assert str(e.value).startswith("stale native extension: run `cd python && python dev_build_core.py`")


def test_a_build_that_differs_from_dev_build_core_warns(monkeypatch, caplog, capsys):
    monkeypatch.setattr(_build, "_warned_build", set())
    res = {"status": "match", "warnings": ["built with the debug profile, expected release (dev_build_core.py)"]}
    with caplog.at_level("WARNING", logger="context_compiler.build"):
        assert _build.enforce(res) is res
    assert "debug profile" in caplog.text and "debug profile" in capsys.readouterr().err
    info = context_compiler._core.build_info()
    assert info["profile"] and "rustc" in info and "features" in info and info["warnings"] == []
