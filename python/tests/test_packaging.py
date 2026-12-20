"""The wheel carries what an installed `cc up` needs: the proxy launcher finds the right script, and build_wheel.py refuses a wheel
that lacks the proxy, the dashboard bundle, the core or a console script. No build is run here."""
import importlib.util
import sys
import zipfile
from pathlib import Path

import pytest

from context_compiler import proxy_main

PYDIR = Path(__file__).resolve().parents[1]


def _load_build_wheel():
    spec = importlib.util.spec_from_file_location("build_wheel_under_test", PYDIR / "build_wheel.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wheel(tmp_path, names, scripts="agentqila=a:b\naq=a:b\ncc=a:b\ncc-dashboard=a:b\ncontext-compiler=a:b\n"):
    path = tmp_path / "w.whl"
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(n, "x")
        z.writestr("context_compiler-0.0.0.dist-info/entry_points.txt", "[console_scripts]\n" + scripts)
    return path


FULL = ["context_compiler/_core.cp312-win_amd64.pyd", "context_compiler/_proxy/cc_proxy.py", "context_compiler/_proxy/cc_runs.py",
        "context_compiler/dashboard/static/index.html", "context_compiler/proxy_main.py", "context_compiler/local_stack.py",
        "agentqila_pytest.py"]


def test_build_wheel_accepts_a_complete_wheel_and_names_what_is_missing(tmp_path, capsys):
    bw = _load_build_wheel()
    bw.verify(_wheel(tmp_path, FULL))
    assert "carries the proxy" in capsys.readouterr().out
    for drop in ("context_compiler/_proxy/cc_proxy.py", "context_compiler/dashboard/static/index.html", "context_compiler/_core.cp312-win_amd64.pyd"):
        with pytest.raises(SystemExit) as e:
            bw.verify(_wheel(tmp_path, [n for n in FULL if n != drop]))
        assert drop.split("/")[-1].split(".")[0] in str(e.value) or "_core" in str(e.value)
    with pytest.raises(SystemExit) as e:
        bw.verify(_wheel(tmp_path, FULL, scripts="cc=a:b\n"))
    assert "console script cc-dashboard" in str(e.value)


def test_build_wheel_refuses_without_a_dashboard_bundle(tmp_path, monkeypatch):
    bw = _load_build_wheel()
    monkeypatch.setattr(bw, "STATIC", tmp_path / "no-static")
    with pytest.raises(SystemExit) as e:
        bw.check_static()
    assert "npm run build" in str(e.value)


def test_the_proxy_script_is_found_in_a_checkout_and_in_a_wheel_layout(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_PROXY_SCRIPT", raising=False)
    found = proxy_main.find_script()
    assert found is not None and found.name == "cc_proxy.py"
    named = tmp_path / "mine.py"
    named.write_text("# proxy")
    monkeypatch.setenv("CC_PROXY_SCRIPT", str(named))
    assert proxy_main.find_script() == named  # an explicit script wins
    monkeypatch.setenv("CC_PROXY_SCRIPT", str(tmp_path / "missing.py"))
    assert proxy_main.find_script() != tmp_path / "missing.py"  # a path that is not a file is ignored


def test_with_no_script_anywhere_the_proxy_command_says_so_instead_of_crashing(monkeypatch, capsys):
    monkeypatch.setattr(proxy_main, "find_script", lambda: None)
    assert proxy_main.main([]) == 2
    assert "build_wheel" in capsys.readouterr().err


def test_the_local_extra_and_the_forced_include_are_in_pyproject():
    text = (PYDIR / "pyproject.toml").read_text(encoding="utf-8")
    assert 'local = [' in text and "pgserver" in text and "fastapi" in text and "anthropic" in text
    assert 'context_compiler/_proxy/*.py' in text and 'format = "wheel"' in text
    assert "python/context_compiler/_proxy/" in (PYDIR.parent / ".gitignore").read_text(encoding="utf-8")


def test_the_pytest_shim_must_be_in_the_wheel_and_the_sdist(tmp_path, capsys):
    import io
    import tarfile
    bw = _load_build_wheel()
    assert "agentqila_pytest.py" in bw.MUST_CONTAIN and "agentqila_pytest.py" in bw.SDIST_MUST_CONTAIN
    with pytest.raises(SystemExit) as e:
        bw.verify(_wheel(tmp_path, [n for n in FULL if n != "agentqila_pytest.py"]))
    assert "agentqila_pytest.py" in str(e.value)

    def sdist(names):
        path = tmp_path / "s.tar.gz"
        with tarfile.open(path, "w:gz") as t:
            for n in names:
                info = tarfile.TarInfo("agentqila-0/" + n)
                info.size = 1
                t.addfile(info, io.BytesIO(b"x"))
        return path
    base = ["context_compiler/_proxy/__init__.py", "context_compiler/_proxy/cc_proxy.py", "context_compiler/_proxy/cc_runs.py"]
    bw.verify_sdist(sdist(base + ["agentqila_pytest.py"]))
    with pytest.raises(SystemExit) as e:
        bw.verify_sdist(sdist(base))
    assert "agentqila_pytest.py" in str(e.value)
