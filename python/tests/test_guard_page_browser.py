"""Headless check of the Guard page rule builder. The built bundle (python/context_compiler/dashboard/static) is served
through Playwright request routing — no port, no proxy, no dashboard process — and every /api call is answered here,
validation and descriptions by the real Rust engine (_core), as the dashboard server would."""
from __future__ import annotations

import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest

from context_compiler import _core

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

STATIC = Path(__file__).resolve().parents[1] / "context_compiler" / "dashboard" / "static"
BASE = "http://cc.test"
CATALOGUE = json.loads(_core.rules_catalogue())
TEMPLATES = json.loads(_core.rules_templates())


def _describe(rule: dict) -> str:
    try:
        return _core.rules_describe(json.dumps(rule))
    except ValueError:
        return ""


def _row(rule: dict, **extra) -> dict:
    row = {**rule, "builtin": rule["id"].startswith("builtin."), "source": "default", "version": 1, "updated_at": None,
           "updated_by": None, "description": _describe(rule), "errors": [], "active": True,
           "fired_7d": 0, "would_fire_7d": 0, "last_fired_at": None}
    row.update(extra)
    return row


CUSTOM = {"id": "spend-warn", "name": "Session over $5", "on": "before_request", "scope": "session",
          "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 5}]}, "then": [{"action": "warn"}]}


class Api:
    """The dashboard API as the page sees it; records what the page called and saved."""

    def __init__(self, read_only: bool = False):
        self.read_only = read_only
        self.calls: list = []
        self.fail_rules = False
        self.channel_posts: list = []
        self.secret_url = "https://hooks.example.com/services/T0/B0/SECRETTOKEN"  # held server-side, never served
        self.saved: list = []
        self.rules = [_row(r) for r in json.loads(_core.rules_from_settings("{}"))]
        self.rules.append(_row(CUSTOM, source="db", updated_at="2026-10-13T10:00:00+00:00", fired_7d=3))
        self.channels = [{"id": "slack-ops", "kind": "webhook", "source": "db", "updated_at": None, "can_edit": True, "can_test": True,
                          "config": {"url": "https://hooks.example.com/…", "format": "slack", "headers": []}}]
        self.firings = [{"id": 7, "created_at": "2026-10-13T10:05:00+00:00", "rule_id": "spend-warn",
                         "rule_name": "Session over $5", "rule_version": 1,
                         "run_id": "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e",
                         "root_run_id": "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e", "request_id": "r1",
                         "trigger": "before_request", "mode": "enforce", "matched": {"session.cost_usd": 5.5},
                         "actions": [{"action": "warn", "outcome": "done"}], "outcome": "done"}]

    @staticmethod
    def _json(route, body, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    def handle(self, route, request):
        path, method = urlparse(request.url).path, request.method
        self.calls.append((method, path))
        if path == "/api/auth/me":
            return self._json(route, {"authenticated": True, "username": "tester", "role": "admin"})
        if path == "/api/events":
            return route.fulfill(status=200, content_type="text/event-stream", body="")
        if path == "/api/rules" and method == "GET" and self.fail_rules:
            return self._json(route, {"error": "boom"}, status=500)
        if path == "/api/rules" and method == "GET":
            return self._json(route, {"rules": self.rules, "read_only": self.read_only})
        if path == "/api/rules" and method == "POST":
            body = json.loads(request.post_data)
            self.saved.append(body)
            return self._json(route, {"ok": True, "id": body["id"], "version": 1})
        if path == "/api/rules/catalogue":
            return self._json(route, CATALOGUE)
        if path == "/api/rules/templates":
            return self._json(route, TEMPLATES)
        if path == "/api/rules/validate":
            res = _core.rules_validate(request.post_data)
            return self._json(route, {"ok": bool(res["ok"]), "errors": list(res["errors"]), "count": int(res["count"])})
        if path == "/api/rules/describe":
            try:
                return self._json(route, {"description": _core.rules_describe(request.post_data)})
            except ValueError as e:
                return self._json(route, {"error": "invalid rule", "errors": list(e.args[0])}, status=400)
        if path == "/api/rules/preview":
            return self._json(route, {"would_fire_count": 4, "sessions": 2, "samples": [], "truncated": False,
                                      "window_days": 7, "cached": False})
        if path == "/api/rules/channels" and method == "GET":
            return self._json(route, {"channels": self.channels, "read_only": self.read_only})
        if path == "/api/rules/channels" and method == "POST":
            self.channel_posts.append(json.loads(request.post_data))
            return self._json(route, {"ok": True, "id": "slack-ops"})
        if path == "/api/rules/channels/slack-ops/test":
            return self._json(route, {"ok": True, "id": "slack-ops", "outcome": "done"})
        if path == "/api/rules/firings":
            return self._json(route, {"firings": self.firings})
        if path == "/api/guard/stops":
            return self._json(route, {"stops": []})
        if path == "/api/guard/restart":
            return self._json(route, {"reachable": False})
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


def open_guard(browser, api: Api, block_wasm: bool = False):
    page = browser.new_page()
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
    page.route("**/*", lambda route, request: _serve(route, request, api))
    if block_wasm:  # registered last, so it is tried first
        page.route(re.compile(r".*\.wasm(\?.*)?$"), lambda route, request: route.fulfill(status=404, body=""))
    page.goto(BASE + "/guard")
    expect(page.get_by_test_id("rule-row-builtin.session_usd")).to_be_visible()
    return page


def _engine_calls(api: Api) -> list:
    return [c for c in api.calls if c[1] in ("/api/rules/validate", "/api/rules/describe")]


def test_builder_turns_a_template_into_a_saved_rule_checked_in_the_browser(browser):
    api = Api()
    page = open_guard(browser, api)
    expect(page.get_by_test_id("rule-row-spend-warn")).to_contain_text("3 fired")
    page.get_by_test_id("new-rule-template").select_option("opus-to-sonnet")
    expect(page.get_by_test_id("validation-source")).to_contain_text("checked in your browser")
    expect(page.get_by_test_id("rule-summary")).to_contain_text("switch to claude-sonnet-5-5")
    page.get_by_label("condition 1 value").fill("fifty")
    expect(page.get_by_test_id("rule-errors")).to_contain_text("when.all[0].value")
    expect(page.get_by_test_id("save-rule")).to_be_disabled()
    page.get_by_label("condition 1 value").fill("50")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    page.get_by_role("button", name="Preview last 7 days").click()
    expect(page.get_by_test_id("rule-preview")).to_contain_text("4 times in 2 sessions")
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert len(api.saved) == 1
    saved = api.saved[0]
    assert saved["id"] == "opus-to-sonnet" and saved["mode"] == "shadow"
    assert saved["then"] == [{"action": "switch_model", "to": "claude-sonnet-5-5"}]
    assert saved["when"]["all"][0] == {"metric": "session.cost_usd", "op": ">", "value": 50}
    assert _engine_calls(api) == [], "live checks must come from the WASM engine, not the server"
    page.close()


def test_wasm_unavailable_falls_back_to_server(browser):
    api = Api()
    page = open_guard(browser, api, block_wasm=True)
    page.get_by_test_id("new-rule").click()
    expect(page.get_by_test_id("validation-source")).to_contain_text("checked on the server")
    expect(page.get_by_test_id("rule-summary")).to_contain_text("warn")
    page.get_by_label("condition 1 value").fill("ten")
    expect(page.get_by_test_id("rule-errors")).to_contain_text("when.all[0].value")
    page.get_by_label("condition 1 value").fill("10")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert api.saved and api.saved[0]["id"].startswith("my-rule")
    assert _engine_calls(api), "the server engine answered the checks"
    page.close()


def test_template_picked_without_wasm_still_gives_a_valid_rule(browser):
    api = Api()
    page = open_guard(browser, api, block_wasm=True)
    page.get_by_test_id("new-rule-template").select_option("opus-to-sonnet")
    expect(page.get_by_test_id("validation-source")).to_contain_text("checked on the server")
    expect(page.get_by_test_id("rule-summary")).to_contain_text("switch to claude-sonnet-5-5")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert api.saved[0]["id"] == "opus-to-sonnet"
    assert api.saved[0]["then"] == [{"action": "switch_model", "to": "claude-sonnet-5-5"}]
    assert ("GET", "/api/rules/templates") in api.calls
    page.close()


def test_enforcing_a_request_changing_rule_asks_first(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("new-rule-template").select_option("opus-to-sonnet")
    expect(page.get_by_test_id("rule-summary")).to_contain_text("switch to")
    page.get_by_test_id("mode-select").select_option("enforce")
    # the question is the dashboard's own dialog (not the browser's): Cancel is the first button, the confirming one the last
    page.get_by_test_id("save-rule").click()
    dialog = page.get_by_test_id("confirm-dialog")
    expect(dialog).to_contain_text("re-cache")
    dialog.get_by_role("button", name="Cancel").click()
    assert api.saved == [], "cancelling the question saves nothing"
    page.get_by_test_id("save-rule").click()
    page.get_by_test_id("confirm-dialog").get_by_role("button").last.click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert api.saved[0]["mode"] == "enforce"
    page.close()


def test_builtin_rule_edits_only_threshold(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("rule-row-builtin.session_usd").get_by_role("button", name="Edit").click()
    expect(page.get_by_label("threshold")).to_have_value("20")
    page.get_by_label("threshold").fill("")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    saved = api.saved[0]
    assert saved["id"] == "builtin.session_usd" and saved["when"]["value"] is None
    canonical = next(r for r in json.loads(_core.rules_from_settings("{}")) if r["id"] == "builtin.session_usd")
    canonical.pop("version", None)  # the server assigns stored versions
    assert {**saved, "when": {**saved["when"], "value": 20}} == canonical  # the repeat (crossing / double) is kept
    page.close()


def test_new_rule_refuses_a_duplicate_id_but_editing_keeps_its_id(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("new-rule").click()
    page.get_by_label("id", exact=True).fill("spend-warn")
    expect(page.get_by_test_id("rule-errors")).to_contain_text("duplicate rule id")
    expect(page.get_by_test_id("save-rule")).to_be_disabled()
    page.get_by_label("id", exact=True).fill("spend-warn-2")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert [s["id"] for s in api.saved] == ["spend-warn-2"]
    # editing the existing rule keeps its id and is allowed
    page.get_by_test_id("rule-row-spend-warn").get_by_role("button", name="Edit").click()
    page.get_by_label("condition 1 value").fill("6")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert api.saved[-1]["id"] == "spend-warn"
    assert api.saved[-1]["when"]["all"][0]["value"] == 6
    page.close()


def test_read_only_dashboard_is_view_only(browser):
    api = Api(read_only=True)
    page = open_guard(browser, api)
    expect(page.get_by_test_id("new-rule")).to_have_count(0)
    expect(page.get_by_test_id("new-rule-template")).to_have_count(0)
    page.get_by_test_id("rule-row-spend-warn").get_by_role("button", name="View").click()
    expect(page.get_by_label("condition 1 value")).to_be_disabled()
    expect(page.get_by_test_id("save-rule")).to_have_count(0)
    page.close()


def test_channels_tab_shows_masked_urls_and_sends_a_test(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("tab-channels").click()
    row = page.get_by_test_id("channel-row-slack-ops")
    expect(row).to_contain_text("https://hooks.example.com/…")
    page.get_by_test_id("channel-test-slack-ops").click()
    expect(page.get_by_test_id("channels-message")).to_contain_text("done")
    assert ("POST", "/api/rules/channels/slack-ops/test") in api.calls
    page.close()


def test_firings_tab_links_to_the_run(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("tab-firings").click()
    row = page.get_by_test_id("firing-row-7")
    expect(row).to_contain_text("Session over $5")
    expect(row.get_by_role("link")).to_have_attribute("href", "/runs/7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e")
    page.close()


def test_import_with_an_invalid_rule_saves_nothing(browser):
    api = Api()
    page = open_guard(browser, api)
    bad = {"id": "bad", "on": "before_request", "when": {"all": [{"metric": "nope", "op": ">", "value": 1}]},
           "then": [{"action": "warn"}]}
    good = {**CUSTOM, "id": "imported-ok"}
    page.get_by_test_id("import-rules").set_input_files(
        {"name": "rules.json", "mimeType": "application/json", "buffer": json.dumps([good, bad]).encode()})
    expect(page.get_by_test_id("import-message")).to_contain_text("nothing imported")
    expect(page.get_by_test_id("import-message")).to_contain_text("bad")
    assert api.saved == []
    page.close()


def test_import_with_an_enforce_rule_asks_once_and_cancel_saves_nothing(browser):
    api = Api()
    page = open_guard(browser, api)
    good = {**CUSTOM, "id": "imported-ok", "mode": "enforce"}
    overwrite = {**CUSTOM, "mode": "shadow"}  # same id as a stored rule
    payload = {"name": "rules.json", "mimeType": "application/json", "buffer": json.dumps([good, overwrite]).encode()}
    page.get_by_test_id("import-rules").set_input_files(payload)
    dialog = page.get_by_test_id("confirm-dialog")
    expect(dialog).to_contain_text("1 imported rule is in enforce mode")
    expect(dialog).to_contain_text("spend-warn")
    expect(dialog).to_contain_text("overwritten")
    dialog.get_by_role("button", name="Cancel").click()
    expect(page.get_by_test_id("import-message")).to_contain_text("cancelled")
    assert api.saved == [], "dismissing the question saves nothing"
    page.get_by_test_id("import-rules").set_input_files(payload)
    page.get_by_test_id("confirm-dialog").get_by_role("button").last.click()
    expect(page.get_by_test_id("import-message")).to_contain_text("Imported 2 rules")
    assert [r["id"] for r in api.saved] == ["imported-ok", "spend-warn"]
    page.close()


def test_channel_webhook_url_never_reaches_the_page(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("tab-channels").click()
    expect(page.get_by_test_id("channel-row-slack-ops")).to_contain_text("hooks.example.com/…")
    assert "SECRETTOKEN" not in page.content()
    page.get_by_test_id("channel-row-slack-ops").get_by_role("button", name="Edit").click()
    expect(page.get_by_label("webhook url")).to_have_value("")
    assert "SECRETTOKEN" not in page.content()
    page.get_by_role("button", name="Save channel").click()
    expect(page.get_by_test_id("channels-message")).to_contain_text("Saved channel")
    post = api.channel_posts[0]  # the scope fields travel with it (org scope: nothing narrower was chosen)
    assert len(api.channel_posts) == 1 and post["config"] == {"format": "slack"}, "an empty URL is not sent"
    assert (post["id"], post["kind"], post["scope_kind"], post["scope_id"]) == ("slack-ops", "webhook", "org", "")
    page.close()


def test_rules_check_failure_shows_a_notice_and_stopped_runs_still_load(browser):
    api = Api()
    api.fail_rules = True
    page = browser.new_page()
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + "/guard")
    expect(page.get_by_test_id("guard-readonly-error")).to_be_visible()
    expect(page.get_by_test_id("guard-stopped-count")).to_contain_text("Stopped runs: 0")  # the stopped runs loaded: none
    page.close()


def test_repeat_control_on_a_builtin_and_a_new_rule(browser):
    api = Api()
    page = open_guard(browser, api)
    page.get_by_test_id("rule-row-builtin.session_usd").get_by_role("button", name="Edit").click()
    expect(page.get_by_label("repeat", exact=True)).to_have_value("crossing")  # the shipped default
    expect(page.get_by_label("repeat step")).to_have_value("double")
    expect(page.get_by_test_id("rule-summary")).to_contain_text("again at $40.00, $80.00, $160.00")
    page.get_by_label("repeat step").select_option("add")
    page.get_by_label("repeat amount").fill("0")
    expect(page.get_by_test_id("rule-errors")).to_contain_text("above 0")
    expect(page.get_by_test_id("save-rule")).to_be_disabled()
    page.get_by_label("repeat amount").fill("25")
    expect(page.get_by_test_id("rule-errors")).to_have_count(0)
    expect(page.get_by_test_id("rule-summary")).to_contain_text("again at $45.00, $70.00")
    page.get_by_test_id("save-rule").click()
    expect(page.get_by_test_id("rules-message")).to_contain_text("Saved")
    assert api.saved[0]["id"] == "builtin.session_usd" and api.saved[0]["repeat"] == {"mode": "crossing", "step": "+25"}
    # a new rule (a spend warning): switch it to once per turn
    page.get_by_test_id("new-rule").click()
    page.get_by_label("repeat", exact=True).select_option("per_turn")
    expect(page.get_by_test_id("rule-summary")).to_contain_text("at most once per turn")
    page.close()
