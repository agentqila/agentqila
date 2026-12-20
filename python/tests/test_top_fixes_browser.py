"""Headless check of the Overview "Top fixes" Tool approvals section. The built bundle is served through Playwright
request routing (no port, no proxy, no dashboard process); every /api call is answered here."""
from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from urllib.parse import urlparse

import pytest

from context_compiler.advisor_tool_decisions import repeated_rejections_across_runs, to_top_fix

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

STATIC = Path(__file__).resolve().parents[1] / "context_compiler" / "dashboard" / "static"
BASE = "http://cc.test"
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
HOSTILE = '<img src=x onerror="window.__pwned=1">'


def _allow_fix() -> dict:
    return {"key": "tool_allow_rule:Bash(git status:*)", "rule": "tool_allow_rule", "discriminator": "Bash(git status:*)",
            "title": "Allow `git status` without asking", "severity": "warn", "occurrences": 24,
            "fix": "Add \"Bash(git status:*)\" to permissions.allow in ~/.claude/settings.json.",
            "assumption": "Wait = time from the previous response.", "if_estimate": False,
            "snippet": {"kind": "settings_allow", "path": "~/.claude/settings.json",
                        "content": '{\n  "permissions": {\n    "allow": ["Bash(git status:*)"]\n  }\n}\n',
                        "note": "Merge into the permissions.allow list of your Claude Code settings."},
            "usd_saved_est": None, "time_lost_s": 720.0,
            "runs": [{"run_id": RUN, "title": "", "usd_saved_est": None, "time_lost_s": None}], "runs_total": 1,
            "gaps": {}, "applied": None}


def _hostile_fix() -> dict:
    """A real finding (Task 9 code) for a tool name carrying HTML: the panel must show it as text."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    rows = [{"created_at": now - timedelta(minutes=i), "client": "claude_code", "request_id": f"r{i}", "run_id": RUN,
             "tool": HOSTILE, "command_class": "", "outcome": "rejected_user", "interrupted": False, "gap_ms": 1000,
             "proposal_usd": 0.5} for i in range(5)]
    (f,) = repeated_rejections_across_runs(rows, now)
    return to_top_fix(f)


class Api:
    def __init__(self, top: dict):
        self.top = top
        self.calls: list = []

    @staticmethod
    def _json(route, body, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    def handle(self, route, request):
        path = urlparse(request.url).path
        self.calls.append((request.method, path))
        if path == "/api/auth/me":
            return self._json(route, {"authenticated": True, "username": "tester", "role": "admin"})
        if path == "/api/events":
            return route.fulfill(status=200, content_type="text/event-stream", body="")
        if path == "/api/advisor/top":
            return self._json(route, self.top)
        return self._json(route, {})


def _serve(route, request, api: Api):
    u = urlparse(request.url)
    if u.netloc != "cc.test":
        return route.abort()
    if u.path.startswith("/api/"):
        return api.handle(route, request)
    if u.path.startswith("/assets/"):
        f = STATIC / u.path.lstrip("/")
    elif u.path.startswith("/static/"):
        f = STATIC / u.path[len("/static/"):]
    else:
        f = STATIC / "index.html"
    if not f.is_file():
        return route.fulfill(status=404, body="")
    ctype = "application/wasm" if f.suffix == ".wasm" else (mimetypes.guess_type(f.name)[0] or "application/octet-stream")
    return route.fulfill(status=200, body=f.read_bytes(), content_type=ctype)


@pytest.fixture(scope="module")
def browser():
    if not (STATIC / "index.html").is_file():
        pytest.fail("dashboard bundle missing: run `npm run build` in dashboard/")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001 - the message says how to fix it
            pytest.fail(f"Chromium did not start ({type(e).__name__}): run `python -m playwright install chromium`")
        yield b
        b.close()


def _top(tool_fixes, decisions=100, partial=False, fixes=()) -> dict:
    d = {"fixes": list(fixes), "applied": [], "partial": False, "runs_scanned": 0,
         "since": "2026-10-08T00:00:00+00:00", "stale": False}
    if tool_fixes is not None:
        d["tool_fixes"] = tool_fixes
        d["tool_decisions"] = {"decisions": decisions, "partial": partial, "limit": 20000}
    return d


def open_overview(browser, api: Api):
    page = browser.new_page()
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + "/")
    expect(page.get_by_text("Top fixes this week")).to_be_visible()
    return page


def test_tool_approval_fixes_show_with_their_snippet_and_no_mark_applied(browser):
    hostile = _hostile_fix()
    page = open_overview(browser, Api(_top([_allow_fix(), hostile])))
    section = page.get_by_test_id("tool-fixes")
    expect(section).to_contain_text("Tool approvals · last 7 days")
    expect(section).to_contain_text("Allow `git status` without asking — 24 in 1 session — 12m 0s lost")
    section.get_by_role("button", name="Allow `git status`").click()
    detail = page.get_by_test_id("tool-fix-detail")
    expect(detail).to_contain_text('"Bash(git status:*)"')
    expect(detail).to_contain_text("~/.claude/settings.json · Merge into the permissions.allow list")
    expect(detail.get_by_role("link", name="session 7d1e2f3a")).to_be_visible()
    # A tool name carrying HTML is text: escaped by the Advisor (quotes), never parsed by the page.
    section.get_by_role("button", name="keeps being refused").click()
    expect(page.get_by_test_id("tool-fix-detail")).to_contain_text("<img src=x onerror='window.__pwned=1'>")
    assert page.locator("[data-testid=tool-fixes] img").count() == 0
    assert page.evaluate("window.__pwned") is None
    expect(page.get_by_text("Mark applied")).to_have_count(0)
    expect(section.get_by_text("applied", exact=True)).to_have_count(0)
    page.close()


def test_no_decisions_recorded_and_no_fixes_found_read_differently(browser):
    page = open_overview(browser, Api(_top([], decisions=0)))
    expect(page.get_by_test_id("tool-fixes-empty")).to_contain_text("no tool decisions recorded")
    expect(page.get_by_test_id("tool-fixes-empty")).to_contain_text("CC_PROXY_TOOL_DECISIONS=0")
    expect(page.get_by_test_id("tool-fixes")).to_have_count(0)
    page.close()
    page = open_overview(browser, Api(_top([], decisions=1234)))
    expect(page.get_by_test_id("tool-fixes-empty")).to_contain_text("1,234 tool decisions in the last 7 days, no fixes")
    expect(page.get_by_test_id("tool-fixes-empty")).not_to_contain_text("CC_PROXY_TOOL_DECISIONS")
    page.close()


def test_a_capped_read_says_partial(browser):
    page = open_overview(browser, Api(_top([_allow_fix()], decisions=20000, partial=True)))
    expect(page.get_by_test_id("tool-fixes-partial")).to_contain_text("based on the newest 20,000 decisions")
    page.close()


def test_the_two_lists_expand_on_their_own(browser):  # Task 10 review I1: one shared open state expanded both
    main = {**_allow_fix(), "title": "Main list fix", "fix": "MAIN DETAIL", "snippet": None, "applied": None}
    page = open_overview(browser, Api(_top([_allow_fix()], fixes=[main])))  # same key in both lists
    page.get_by_test_id("tool-fixes").get_by_role("button", name="Allow `git status`").click()
    expect(page.get_by_test_id("tool-fix-detail")).to_be_visible()
    expect(page.get_by_text("MAIN DETAIL")).to_have_count(0)
    page.get_by_role("button", name="Main list fix").click()
    expect(page.get_by_text("MAIN DETAIL")).to_be_visible()
    expect(page.get_by_test_id("tool-fix-detail")).to_be_visible()
    page.get_by_test_id("tool-fixes").get_by_role("button", name="Allow `git status`").click()
    expect(page.get_by_test_id("tool-fix-detail")).to_have_count(0)
    expect(page.get_by_text("MAIN DETAIL")).to_be_visible()
    page.close()


def test_an_older_server_without_tool_fixes_shows_nothing_extra(browser):
    page = open_overview(browser, Api(_top(None)))
    expect(page.get_by_text("No fixes found in this week's runs.")).to_be_visible()
    expect(page.get_by_test_id("tool-fixes-empty")).to_have_count(0)
    page.close()
