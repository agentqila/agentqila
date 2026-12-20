"""`aq quickstart --mode hybrid` (ten-minute setup, Slice 3): one diff covers the client files AND `.env`, two proofs land on the
same application, an SDK already pointed at the proxy is refused with the fix line, `--undo` restores both. Fakes only."""
from __future__ import annotations

import pytest

from context_compiler import quickstart as qs
from context_compiler import local_stack as ls

from test_quickstart import FakeClient, ORIGINAL_SETTINGS, SECRET, _parse, _proof, stack, tmp_home, wired_home  # noqa: F401


@pytest.fixture()
def hybrid_home(wired_home):
    """Claude Code settings AND a Python project with its own `.env`."""
    settings, project = wired_home
    (project / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (project / ".env").write_bytes(b"OPENAI_API_KEY=sk-keep-me\r\nDEBUG=1\r\n")
    return settings, project


def _e_proof(app="app_1"):
    return qs.Proof(True, "", "run-e1", "http://127.0.0.1:8741/runs/run-e1", 0, "embedded", app)


def _go(args, lines, **hooks):
    hooks.setdefault("verify", lambda *a, **k: _proof())
    hooks.setdefault("verify_embedded", lambda *a, **k: _e_proof())
    hooks.setdefault("same_app", lambda *a, **k: True)
    return ls.run_quickstart(args, lines.append, client=hooks.pop("client", FakeClient()), ask=lambda p: "y", env={"CC_ADMIN_TOKEN": "t"}, **hooks)


def test_one_diff_covers_client_files_and_env(hybrid_home, stack):
    settings, project = hybrid_home
    before = (settings.read_bytes(), (project / ".env").read_bytes())
    lines = []
    rc = _go(_parse("--mode", "hybrid", "--dry-run", "--project-dir", str(project)), lines)
    text = "\n".join(lines)
    assert rc == 0 and stack["up"] == []
    assert (settings.read_bytes(), (project / ".env").read_bytes()) == before
    assert str(settings) in text and str(project / ".env") in text  # both files in ONE diff
    assert text.count("mode: hybrid") >= 1 and "ANTHROPIC_BASE_URL" in text and "CC_CLIENT_ID" in text
    assert "import context_compiler.autowire" in text and SECRET not in text


def test_two_proofs_same_application(hybrid_home, stack):
    settings, project = hybrid_home
    lines, client = [], FakeClient()
    rc = _go(_parse("--mode", "hybrid", "--yes", "--no-browser", "--project-dir", str(project)), lines, client=client)
    text = "\n".join(lines)
    assert rc == 0
    assert "governed: yes  mode: observe  run: http://127.0.0.1:8741/runs/run-1" in text  # the proxy proof
    assert "governed: yes  mode: observe  runtime: embedded  run: http://127.0.0.1:8741/runs/run-e1" in text  # the embedded proof
    assert "hybrid: yes  application: app_1" in text
    assert stack["up"][0].mode == "hybrid"
    # ONE application with both credentials: created once as `both`, reused by name
    assert [c for c in client.calls if c[0] == "ensure"] == [("ensure", "proj", "both")]
    assert ("mint",) in client.calls and "CC_CLIENT_ID=cid" in (project / ".env").read_text(encoding="utf-8")
    assert SECRET not in text


def test_runs_on_two_applications_fail_the_hybrid_proof(hybrid_home, stack):
    _, project = hybrid_home
    lines = []
    rc = _go(_parse("--mode", "hybrid", "--yes", "--no-browser", "--project-dir", str(project)), lines, same_app=lambda *a, **k: False)
    text = "\n".join(lines)
    assert rc == 1 and "governed: no  check: application_bound  fix: " in text and "hybrid: yes" not in text and "ONETIME" not in text


def test_a_failed_embedded_half_fails_the_whole_proof(hybrid_home, stack):
    _, project = hybrid_home
    lines = []
    rc = _go(_parse("--mode", "hybrid", "--yes", "--no-browser", "--project-dir", str(project)), lines,
             verify_embedded=lambda *a, **k: qs.Proof(False, "embedded_not_active", runtime="embedded"))
    text = "\n".join(lines)
    assert rc == 1 and "governed: no  check: credential_valid" in text and "hybrid: yes" not in text


@pytest.mark.parametrize("line", ["ANTHROPIC_BASE_URL=http://127.0.0.1:8760", "export OPENAI_BASE_URL=\"http://127.0.0.1:8760/v1\""])
def test_an_env_already_pointing_sdks_at_the_proxy_is_refused_with_the_fix_line(hybrid_home, stack, line):
    settings, project = hybrid_home
    (project / ".env").write_text(line + "\n", encoding="utf-8")
    before = ((project / ".env").read_bytes(), settings.read_bytes())
    lines = []
    rc = _go(_parse("--mode", "hybrid", "--yes", "--no-browser", "--project-dir", str(project)), lines)
    text = "\n".join(lines)
    assert rc == 1 and stack["up"] == []  # refused before anything started
    assert "embedded_behind_proxy" in text and "_BASE_URL" in text and "Remove" in text and "--mode proxy" in text
    assert ((project / ".env").read_bytes(), settings.read_bytes()) == before


def test_an_sdk_url_of_the_provider_itself_is_not_refused(hybrid_home, stack):
    _, project = hybrid_home
    (project / ".env").write_text("OPENAI_BASE_URL=https://api.openai.com/v1\n", encoding="utf-8")
    assert _go(_parse("--mode", "hybrid", "--yes", "--no-browser", "--project-dir", str(project)), []) == 0


def test_the_guard_also_reads_the_shell_environment(hybrid_home, stack, monkeypatch):
    _, project = hybrid_home
    monkeypatch.setattr(qs, "base_url_pairs", lambda project, environ=None: [("OPENAI_BASE_URL", "http://127.0.0.1:8760/v1")])
    assert _go(_parse("--mode", "hybrid", "--yes", "--project-dir", str(project)), []) == 1


def test_undo_restores_both_files_byte_for_byte(hybrid_home, stack):
    settings, project = hybrid_home
    original = (settings.read_bytes(), (project / ".env").read_bytes())
    assert original[0] == ORIGINAL_SETTINGS.encode("utf-8")
    assert _go(_parse("--mode", "hybrid", "--yes", "--no-browser", "--project-dir", str(project)), []) == 0
    assert (settings.read_bytes(), (project / ".env").read_bytes()) != original
    assert _go(_parse("--undo", "--project-dir", str(project)), []) == 0
    assert (settings.read_bytes(), (project / ".env").read_bytes()) == original and stack["down"] == 1


def test_same_application_needs_both_runs_on_the_one_application():
    def http(method, url, body, headers, timeout):
        assert "/applications/app_1/runs" in url
        return 200, {"runs": [{"run_id": r} for r in ("p1", "e1", "x")]}

    kw = dict(dashboard="http://127.0.0.1:8741", workspace="ws_default", application_id="app_1", bearer="b", http=http)
    assert qs.same_application(proxy_run="p1", embedded_run="e1", **kw)
    assert not qs.same_application(proxy_run="p1", embedded_run="other", **kw)
    assert not qs.same_application(proxy_run="nope", embedded_run="e1", **kw)
