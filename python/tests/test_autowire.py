"""autowire: configuration discovery, fail-soft start-up, idempotence and the two spellings (no network beyond a closed
loopback port, no Postgres; the success path is covered by test_autowire_live_pg.py)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from context_compiler import autowire as aw

PYDIR = str(Path(__file__).resolve().parents[1])


@pytest.fixture(autouse=True)
def _clean():
    aw.reset()
    yield
    aw.reset()


def _env(tmp_path, **kv):
    return {"PATH": os.environ.get("PATH", ""), **kv}


def test_env_file_reads_only_cc_keys_and_the_real_environment_wins(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# comment\nOPENAI_API_KEY=sk-not-ours\nCC_URL="http://127.0.0.1:1"\nexport CC_WORKSPACE=ws_a # c\nCC_TOKEN=\n', encoding="utf-8")
    assert aw.read_env_file(f) == {"CC_URL": "http://127.0.0.1:1", "CC_WORKSPACE": "ws_a", "CC_TOKEN": ""}
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert aw.find_env_file(nested, {}) == f
    assert aw.find_env_file(nested, {"CC_ENV_FILE": str(tmp_path / "missing")}) is None


def test_no_configuration_passes_through_with_one_warning(tmp_path, capsys):
    one = aw.autowire(environ={}, env_file=str(tmp_path / "none.env"))
    assert one.active is False and one.reason == "not_configured"
    assert one.govern("agent") == "agent"  # unchanged
    again = aw.autowire(environ={})
    assert again is one  # idempotent: no second warning, no second wiring
    err = capsys.readouterr().err
    assert err.count("[context-compiler]") == 1 and "cc init" in err


def test_a_dashboard_that_is_down_passes_through_and_names_it(tmp_path, capsys):
    from context_compiler import catalog
    env = {"CC_URL": "http://127.0.0.1:9", "CC_TOKEN": catalog.token_mint()["token"],
           "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"}
    res = aw.autowire(environ=env, env_file=str(tmp_path / "none.env"))
    assert res.active is False and res.reason == "dashboard_unreachable"
    err = capsys.readouterr().err
    assert "did not answer" in err and "ccwt_" not in err  # no credential in the warning


def test_strict_turns_a_bad_configuration_into_an_exception(tmp_path):
    with pytest.raises(RuntimeError, match="not_configured"):
        aw.autowire(environ={}, strict=True, env_file=str(tmp_path / "none.env"))


def test_switched_off_is_a_passthrough(tmp_path):
    res = aw.autowire(environ={"CC_AUTOWIRE": "off", "CC_URL": "http://x"}, env_file=str(tmp_path / "none.env"))
    assert res.reason == "disabled"


def _run(code, tmp_path, **env):
    full = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": PYDIR, "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), **env}
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path, env=full, timeout=120)


def test_the_import_is_the_one_line_and_the_package_attribute_is_the_explicit_call(tmp_path):
    imp = _run("import context_compiler.autowire as a; print(a.status().reason)", tmp_path)
    assert imp.returncode == 0, imp.stderr
    assert imp.stdout.strip() == "not_configured" and imp.stderr.count("[context-compiler]") == 1
    explicit = _run("import context_compiler as c; print(c.autowire() .reason); print(c.autowire().reason)", tmp_path)
    assert explicit.returncode == 0, explicit.stderr
    assert explicit.stdout.split() == ["not_configured", "not_configured"] and explicit.stderr.count("[context-compiler]") == 1
    off = _run("import context_compiler.autowire as a; print(a.status())", tmp_path, CC_AUTOWIRE_ON_IMPORT="0")
    assert off.stdout.strip() == "None" and "[context-compiler]" not in off.stderr


def test_the_wheel_exposes_the_cc_console_script_and_the_autowire_module():
    text = (Path(PYDIR) / "pyproject.toml").read_text(encoding="utf-8")
    assert 'cc = "context_compiler.cli:main"' in text
    assert (Path(PYDIR) / "context_compiler" / "autowire.py").is_file()
