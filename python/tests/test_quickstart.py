"""`aq quickstart`: detection (Rust rules, Python facts), one diff, undo, proof, sign-in link. No Postgres, no network, no
real provider: the stack, the dashboard client and the provider are fakes; the core is the real compiled one."""
from __future__ import annotations

import pytest

from context_compiler import quickstart as qs


@pytest.fixture()
def tmp_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return home


def _row(rows, client):
    return next(r for r in rows if r["client"] == client)


@pytest.mark.parametrize("os_name", ["windows", "macos", "linux"])
def test_detect_finds_claude_code_by_its_settings_file_on_each_os(tmp_home, os_name):
    (tmp_home / ".claude").mkdir()
    (tmp_home / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    rows = qs.detect(tmp_home, {}, which=lambda c: None, os_name=os_name)
    assert _row(rows, "claude_code")["found"] and _row(rows, "claude_code")["will_wire"]
    assert not _row(rows, "codex")["found"]


def test_detect_uses_the_os_table_for_editors(tmp_home):
    d = tmp_home / ".config" / "Cursor" / "User"
    d.mkdir(parents=True)
    rows = qs.detect(tmp_home, {}, which=lambda c: None, os_name="linux")
    assert _row(rows, "cursor")["found"] and not _row(rows, "cursor")["will_wire"]
    assert not _row(qs.detect(tmp_home, {}, which=lambda c: None, os_name="macos"), "cursor")["found"]


def test_detect_command_on_path_and_key_names_only(tmp_home):
    rows = qs.detect(tmp_home, {"OPENAI_API_KEY": "sk-secret-value", "EMPTY": ""}, which=lambda c: "/bin/codex" if c == "codex" else None, os_name="linux")
    assert _row(rows, "codex")["found"]
    sdk = _row(rows, "sdk")
    assert sdk["found"] and not sdk["will_wire"]
    assert "sk-secret-value" not in repr(rows)


def test_detect_nothing_found_says_so(tmp_home):
    rows = qs.detect(tmp_home, {}, which=lambda c: None, os_name="linux")
    assert not any(r["found"] for r in rows)
    assert all("not found" in line or "Detected" in line for line in qs.render_detection(rows))


# ---------------------------------------------------------------------------------------------------------- one diff, undo
import argparse
import json

from context_compiler import local_stack as ls

SECRET = "tok-SECRET-do-not-print"
ORIGINAL_SETTINGS = '{\r\n  "theme": "dark",\r\n  "env": {"KEEP": "1"}\r\n}\r\n'


class FakeClient:
    """The dashboard calls quickstart makes, answered locally."""

    def __init__(self):
        self.calls = []
        self._token = ""

    def use_token(self, b):
        self._token = b

    def bearer(self):
        return self._token

    def login(self, u, p):
        self._token = "bearer-x"

    def workspaces(self):
        return [{"id": "ws_default", "name": "Default"}]

    def ensure_application(self, ws, name, mode, profile=None):
        self.calls.append(("ensure", name, mode))
        return {"application_id": "app_1", "name": name}

    def issue_credentials(self, ws, app):
        return {"client_id": "cid", "client_secret": SECRET}

    def mint_proxy_token(self, ws, app):
        self.calls.append(("mint",))
        return {"token": SECRET}

    def signin_link(self, nxt="/"):
        self.calls.append(("link", nxt))
        return {"url": "http://127.0.0.1:8741/auth/signin-link?t=ONETIME&next=" + nxt, "expires_in": 300}


@pytest.fixture()
def stack(monkeypatch, tmp_path):
    """A running stack that is only a recorded state; `up` and `down` are observed."""
    seen = {"up": [], "down": 0}
    state = {"dashboard": {"url": "http://127.0.0.1:8741"}, "proxy": {"url": "http://127.0.0.1:8760"}, "workspace": "ws_default"}
    monkeypatch.setattr(ls, "run_up", lambda args, out=print: (seen["up"].append(args), 0)[1])
    monkeypatch.setattr(ls, "read_state", lambda home: state)
    monkeypatch.setattr(ls, "down", lambda home, out=print: (seen.update(down=seen["down"] + 1), True)[1])
    return seen


def _parse(*argv):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command")
    ls.add_arguments(sub)
    return ap.parse_args(["quickstart", *argv])


@pytest.fixture()
def wired_home(tmp_home, tmp_path):
    (tmp_home / ".claude").mkdir()
    settings = tmp_home / ".claude" / "settings.json"
    settings.write_bytes(ORIGINAL_SETTINGS.encode("utf-8"))
    project = tmp_path / "proj"
    project.mkdir()
    return settings, project


def _proof():
    return qs.Proof(True, "", "run-1", "http://127.0.0.1:8741/runs/run-1", 200)


def _run(args, lines, client=None, answer=None, verify=None):
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return answer if answer is not None else "n"

    rc = ls.run_quickstart(args, lines.append, client=client or FakeClient(), ask=ask, env={"CC_ADMIN_TOKEN": "t"},
                           verify=verify or (lambda *a, **k: _proof()))
    return rc, asked


def test_dry_run_shows_one_diff_writes_nothing_and_starts_nothing(wired_home, stack):
    settings, project = wired_home
    before = settings.read_bytes()
    lines = []
    rc, asked = _run(_parse("--dry-run", "--project-dir", str(project)), lines)
    text = "\n".join(lines)
    assert rc == 0 and asked == []
    assert settings.read_bytes() == before and not (project / ".cc").exists()
    assert stack["up"] == []  # nothing started
    assert str(settings) in text and "init.json" in text and "dry run: nothing" in text
    assert text.count("ANTHROPIC_BASE_URL") >= 1 and SECRET not in text


def test_without_yes_it_asks_once_and_declining_writes_nothing(wired_home, stack):
    settings, project = wired_home
    before = settings.read_bytes()
    lines = []
    rc, asked = _run(_parse("--project-dir", str(project)), lines, answer="n")
    assert rc == 1 and len(asked) == 1
    assert settings.read_bytes() == before


def test_yes_writes_the_diffed_files_and_proves_it(wired_home, stack):
    settings, project = wired_home
    lines = []
    rc, asked = _run(_parse("--yes", "--no-browser", "--project-dir", str(project)), lines)
    text = "\n".join(lines)
    assert rc == 0 and asked == []
    cfg = json.loads(settings.read_text(encoding="utf-8"))
    assert cfg["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8760" and cfg["env"]["KEEP"] == "1" and cfg["theme"] == "dark"
    assert (project / ".cc" / "init.json").is_file() and list((project / ".cc" / "backups").iterdir())
    assert "governed: yes  mode: observe  run: http://127.0.0.1:8741/runs/run-1" in text
    assert SECRET not in text


def test_second_run_reports_already_wired(wired_home, stack):
    settings, project = wired_home
    _run(_parse("--yes", "--no-browser", "--project-dir", str(project)), [])
    after_first = settings.read_bytes()
    lines = []
    rc, _ = _run(_parse("--yes", "--no-browser", "--project-dir", str(project)), lines)
    assert rc == 0 and "already wired" in "\n".join(lines)
    assert settings.read_bytes() == after_first


def test_undo_restores_byte_identical_files_and_stops_the_stack(wired_home, stack):
    settings, project = wired_home
    original = settings.read_bytes()
    _run(_parse("--yes", "--no-browser", "--project-dir", str(project)), [])
    assert settings.read_bytes() != original
    lines = []
    rc, _ = _run(_parse("--undo", "--project-dir", str(project)), lines)
    assert rc == 0 and settings.read_bytes() == original
    assert not (project / ".cc" / "init.json").exists()
    assert stack["down"] == 1


def test_preset_defaults_to_solo_observe_and_unknown_presets_are_refused_by_the_parser(wired_home, stack, capsys):
    settings, project = wired_home
    lines = []
    args = _parse("--yes", "--no-browser", "--project-dir", str(project))
    _run(args, lines)
    assert "preset: solo (governance observe, level O1, content capture off)" in "\n".join(lines)
    assert stack["up"][0].governance == "observe"
    with pytest.raises(SystemExit):
        _parse("--preset", "enterprise")
    assert _parse().preset is None  # the default is the core's, not a Python literal


# ---------------------------------------------------------------------------------------------------------- the proof
class FakeHttp:
    """The dashboard and the proxy, answered locally. `runs_after` = run ids the dashboard lists after the request."""

    def __init__(self, proxy_status=200, post=(200, {}), runs_before=("old",), runs_after=("old", "new1"), dashboard_ok=True):
        self.proxy_status, self.post, self.dashboard_ok = proxy_status, post, dashboard_ok
        self.before, self.after, self.posted, self.headers = list(runs_before), list(runs_after), 0, None

    def __call__(self, method, url, body, headers, timeout):
        if url.endswith("/__cc_status"):
            return self.proxy_status, {}
        if "/api/runs" in url:
            if not self.dashboard_ok:
                return 0, None
            return 200, {"runs": [{"run_id": r} for r in (self.after if self.posted else self.before)]}
        if url.endswith("/v1/messages"):
            self.posted += 1
            self.headers = headers
            return self.post
        raise AssertionError(url)


def _verify(http, **kw):
    t = {"now": 0.0}

    def clock():
        t["now"] += 10.0  # every look at the clock is 10 s later: a missing run times out without sleeping
        return t["now"]

    return qs.verify_governed(dashboard="http://127.0.0.1:8741", proxy_url="http://127.0.0.1:8760", token="t", api_key=kw.get("api_key", ""),
                              bearer="b", http=http, wait_s=25.0, sleep=lambda s: None, clock=clock)


def test_proof_line_is_exact_when_the_request_is_governed_and_the_run_is_read_back():
    http = FakeHttp()
    p = _verify(http)
    assert p.ok and p.run_id == "new1" and http.posted == 1
    assert p.line() == "governed: yes  mode: observe  run: http://127.0.0.1:8741/runs/new1  provider: not checked (no key)"


def test_a_provider_refusal_still_counts_as_governed_when_the_run_is_recorded():
    assert _verify(FakeHttp(post=(401, {"error": {"type": "authentication_error"}}))).ok


def test_a_rejected_real_key_stays_governed_but_says_so_and_has_a_fix_line():
    p = _verify(FakeHttp(post=(401, {"error": {}})), api_key="sk-ant-BADKEY")
    assert p.ok and p.line().startswith("governed: yes  mode: observe  run: ") and p.line().endswith("  provider: 401 (key rejected)")
    fix = p.lines()[1]
    assert fix.startswith("fix: ") and "sk-ant-BADKEY" not in repr(p.lines())
    assert _verify(FakeHttp(post=(403, {"error": {}})), api_key="k").line().endswith("provider: 403 (key rejected)")


def test_without_a_key_the_provider_is_not_checked_and_a_good_answer_says_200():
    no_key = _verify(FakeHttp(post=(401, {"error": {}})))
    assert no_key.ok and no_key.line().endswith("  provider: not checked (no key)") and len(no_key.lines()) == 1
    good = _verify(FakeHttp(post=(200, {})), api_key="sk-ant-OK")
    assert good.line().endswith("  provider: 200") and len(good.lines()) == 1


def test_a_successful_proof_without_a_key_records_it_and_silences_the_missing_key_warning(tmp_path):
    assert ls.provider_key_warning({}, tmp_path) is not None
    ls._record_proof({"home": str(tmp_path)}, True, "")
    assert ls.provider_key_warning({}, tmp_path) is None
    ls._record_proof({"home": str(tmp_path)}, False, "no_provider_key")
    assert ls.provider_key_warning({}, tmp_path) is not None


def test_the_detection_table_and_the_frameworks_line_agree_about_an_installed_sdk():
    rows = [{"client": "sdk", "label": "Anthropic / OpenAI SDK", "found": False, "will_wire": False, "reason": "not found"}]
    assert "not found" in "\n".join(qs.render_detection(rows))
    text = "\n".join(qs.render_detection(rows, ["openai-sdk"]))
    assert "not found" not in text and "found" in text
    assert qs.sdk_env_lines("http://p", rows, ["openai-sdk"]) and not qs.sdk_env_lines("http://p", rows, [])


def test_the_provider_key_only_travels_in_the_request_header_and_is_never_in_the_result():
    http = FakeHttp()
    p = _verify(http, api_key="sk-ant-REALKEY")
    assert http.headers["x-api-key"] == "sk-ant-REALKEY" and "sk-ant-REALKEY" not in repr(p) + p.line()


def test_without_a_key_a_placeholder_bearer_is_sent_so_a_login_only_user_is_still_proven():
    http = FakeHttp()
    assert _verify(http).ok
    assert http.headers["Authorization"] == "Bearer aq-quickstart-probe" and "x-api-key" not in http.headers


@pytest.mark.parametrize("http,stage", [
    (FakeHttp(proxy_status=0), "proxy_down"),
    (FakeHttp(dashboard_ok=False), "dashboard_down"),
    (FakeHttp(post=(503, {"error": {"code": "provider_key_missing"}})), "no_provider_key"),
    (FakeHttp(post=(0, None)), "proxy_down"),
    (FakeHttp(runs_after=("old",)), "run_missing"),
    (FakeHttp(post=(403, {}), runs_after=("old",)), "request_refused"),
])
def test_a_failed_proof_names_the_stage_and_a_real_doctor_check(http, stage):
    p = _verify(http)
    assert not p.ok and p.stage == stage
    from context_compiler import _core
    f = qs.failure(stage)
    assert f["check"] in _core.doctor_checks() and f["fix"]
    line = p.line()
    assert line.startswith(f"governed: no  check: {f['check']}  fix: ")


def test_a_failed_proof_exits_1_and_prints_governed_no_with_the_check(wired_home, stack):
    settings, project = wired_home
    lines = []
    bad = lambda *a, **k: qs.Proof(False, "proxy_down")  # noqa: E731
    rc, _ = _run(_parse("--yes", "--no-browser", "--project-dir", str(project)), lines, verify=bad)
    text = "\n".join(lines)
    assert rc == 1 and "governed: no  check: proxy  fix: " in text and "governed: yes" not in text
    assert "ONETIME" not in text  # no sign-in link for a failed proof


def test_the_sign_in_link_is_printed_once_and_opened_unless_told_not_to(wired_home, stack, monkeypatch):
    settings, project = wired_home
    opened = []
    import webbrowser
    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u))
    lines, client = [], FakeClient()
    rc, _ = _run(_parse("--yes", "--project-dir", str(project)), lines, client=client)
    assert rc == 0 and ("link", "/runs/run-1") in client.calls
    assert "See it: http://127.0.0.1:8741/auth/signin-link?t=ONETIME" in "\n".join(lines)
    assert len(opened) == 1 and "ONETIME" in opened[0]
    opened.clear()
    _run(_parse("--yes", "--no-browser", "--project-dir", str(project)), [])
    assert opened == []


def test_a_custom_stack_home_reaches_the_wiring_so_it_finds_that_stacks_password(wired_home, stack, monkeypatch, tmp_path):
    from context_compiler import wiring
    seen = {}
    monkeypatch.setattr(wiring, "run_init", lambda args, **kw: (seen.update(args=args), 0)[1])
    _run(_parse("--yes", "--no-browser", "--home", str(tmp_path / "uphome"), "--project-dir", str(wired_home[1])), [])
    assert seen["args"].up_home == str(tmp_path / "uphome")
    ap = argparse.ArgumentParser()
    wiring.add_arguments(ap)
    assert ap.parse_args(["--up-home", "x"]).up_home == "x"


def test_a_shared_preset_is_refused_before_anything_is_written_or_started(wired_home, stack):
    settings, project = wired_home
    before = settings.read_bytes()
    lines = []
    rc, asked = _run(_parse("--preset", "team", "--yes", "--project-dir", str(project)), lines)
    text = "\n".join(lines)
    assert rc == 1 and asked == [] and stack["up"] == []
    assert "loopback" in text and "--preset solo" in text
    assert settings.read_bytes() == before and not (project / ".cc").exists()


def test_a_preset_alias_resolves_and_the_diff_is_shown_first(wired_home, stack):
    settings, project = wired_home
    lines = []
    rc, _ = _run(_parse("--preset", "local-dev", "--yes", "--no-browser", "--project-dir", str(project)), lines)
    text = "\n".join(lines)
    assert rc == 0 and "preset solo:" in text and text.index("preset solo:") < text.index("preset: solo (governance")
    assert stack["up"][0].preset == "solo"
