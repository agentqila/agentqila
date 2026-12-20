"""scripts/wheel_smoke.py: argument parsing, the "Rust is on PATH" guard and the command plan. No venv is created here."""
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "wheel_smoke.py"


@pytest.fixture(scope="module")
def ws():
    spec = importlib.util.spec_from_file_location("wheel_smoke_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_args_requires_a_wheel_dir_or_an_sdist(ws, capsys):
    with pytest.raises(SystemExit) as e:
        ws.parse_args([])
    assert e.value.code == 2
    a = ws.parse_args(["--wheel-dir", "dist/wheels"])
    assert a.wheel_dir == "dist/wheels" and a.sdist is None
    assert ws.parse_args(["--sdist", "x.tar.gz"]).sdist == "x.tar.gz"
    with pytest.raises(SystemExit):
        ws.parse_args(["--wheel-dir", "d", "--sdist", "x.tar.gz"])


def test_rust_on_path_guard_names_what_it_found(ws, tmp_path):
    (tmp_path / "bin").mkdir()
    for n in ("cargo", "cargo.exe", "rustc", "rustc.exe"):
        (tmp_path / "bin" / n).write_text("")
        (tmp_path / "bin" / n).chmod(0o755)
    found = ws.rust_on_path(str(tmp_path / "bin"))
    assert {Path(f).stem for f in found} == {"cargo", "rustc"}
    assert ws.rust_on_path(str(tmp_path)) == []


def test_wheel_mode_refuses_when_rust_is_on_path(ws, tmp_path, monkeypatch, capsys):
    (tmp_path / "w.whl").write_text("x")
    monkeypatch.setattr(ws, "rust_on_path", lambda path=None: ["/usr/bin/cargo"])
    called = []
    monkeypatch.setattr(ws, "run", lambda *a, **k: called.append(a))
    assert ws.main(["--wheel-dir", str(tmp_path)]) == 2
    assert "cargo" in capsys.readouterr().err and not called


def test_wheel_mode_refuses_an_empty_wheel_dir(ws, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ws, "rust_on_path", lambda path=None: [])
    assert ws.main(["--wheel-dir", str(tmp_path)]) == 2
    assert "no wheel" in capsys.readouterr().err


def test_install_command_is_binary_only_and_local_first(ws, tmp_path):
    cmd = ws.install_command("/v/python", tmp_path, "agentqila")
    assert cmd[:4] == ["/v/python", "-m", "pip", "install"]
    assert "--only-binary" in cmd and cmd[cmd.index("--only-binary") + 1] == ":all:"
    assert "--find-links" in cmd and cmd[-1] == "agentqila"


def test_sdist_install_is_the_documented_rust_fallback(ws, tmp_path):
    cmd = ws.install_command("/v/python", tmp_path / "a.tar.gz", "agentqila", sdist=True)
    assert "--no-binary" in cmd and "--only-binary" not in cmd
    assert "Rust" in ws.SDIST_NOTE and "cargo" in ws.SDIST_NOTE


def test_sdist_mode_needs_rust_and_says_so(ws, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ws, "rust_on_path", lambda path=None: [])
    (tmp_path / "a.tar.gz").write_text("x")
    assert ws.main(["--sdist", str(tmp_path / "a.tar.gz")]) == 2
    assert "Rust" in capsys.readouterr().err


def test_doctor_exit_codes(ws):
    assert ws.doctor_ok(0, json.dumps({"checks": []}))
    assert ws.doctor_ok(1, json.dumps({"checks": []}))
    assert not ws.doctor_ok(2, json.dumps({}))
    assert not ws.doctor_ok(0, "not json")


def test_smoke_runs_the_plan_in_order(ws, tmp_path, monkeypatch):
    (tmp_path / "w.whl").write_text("x")
    monkeypatch.setattr(ws, "rust_on_path", lambda path=None: [])
    seen = []

    def fake_run(argv, **kw):
        seen.append([str(a) for a in argv])
        return ws.Result(0, '{"checks": []}' if "doctor" in " ".join(map(str, argv)) else "agentqila 0.2.0", "")

    monkeypatch.setattr(ws, "run", fake_run)
    assert ws.main(["--wheel-dir", str(tmp_path)]) == 0
    flat = [" ".join(s) for s in seen]
    kinds = [("venv" if "-m venv" in f else "pip" if "pip install" in f else "version" if "--version" in f
              else "doctor" if "doctor" in f else "import" if "_core" in f else "?") for f in flat]
    assert kinds == ["venv", "pip", "version", "doctor", "import"], flat
    assert "--json" in flat[3]
