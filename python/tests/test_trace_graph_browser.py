"""Headless check of the pipeline graph (TraceFlowGraph) on the classic trace page: the tool_decisions node is
drawn on the request path between provider_policy and ask_first. The built bundle is served through Playwright
request routing (no port, no dashboard process); /api/trace/graph is answered with trace.build_graph's output."""
from __future__ import annotations

import json
import re

import pytest

from context_compiler.trace import COMPONENT_IDS, COMPONENTS, RECORDING_COMPONENTS, build_graph

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

from test_guard_page_browser import BASE, STATIC, _serve  # noqa: E402


class GraphApi:
    """Answers the trace page's API calls: one window graph where tool_decisions warned on 2 of 10 requests."""

    def __init__(self):
        comps = [{"component": c, "requests": 10, "fired": 0} for c in COMPONENT_IDS]
        acts = [{"component": "tool_decisions", "action": "warned", "requests": 2},
                {"component": "tool_decisions", "action": "passed", "requests": 8},
                {"component": "forward", "action": "passed", "requests": 9},
                {"component": "forward", "action": "error", "requests": 1},
                {"component": "prompt_scoring", "action": "skipped", "requests": 10},
                {"component": "dictionary", "action": "skipped", "requests": 10}]
        decisions = [{"component": "prompt_scoring", "action": "skipped", "text": "prompt scoring off", "requests": 10},
                     {"component": "dictionary", "action": "skipped", "text": "protected: user", "requests": 10}]
        self.graph = build_graph(comps, acts, 10, "2026-10-15T00:00:00+00:00", [], decisions)

    def handle(self, route, request):
        path = request.url.split("cc.test", 1)[1].split("?", 1)[0]
        if path == "/api/auth/me":
            body = {"authenticated": True, "username": "tester", "role": "admin"}
        elif path == "/api/trace/graph":
            body = self.graph
        elif path == "/api/events":
            return route.fulfill(status=200, content_type="text/event-stream", body="")
        else:
            body = {}
        return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))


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


def test_tool_decisions_node_sits_between_provider_policy_and_ask_first(browser):
    api = GraphApi()
    page = browser.new_page()
    try:
        page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
        page.route("**/*", lambda route, request: _serve(route, request, api))
        page.goto(BASE + "/classic/trace")
        node = page.locator("g.tfg-node[aria-label^='Tool decisions']")
        expect(node).to_be_visible()
        expect(node).to_have_attribute("aria-label", re.compile(r"^Tool decisions\. Ran in 10 of 10 requests; acted \(applied, warned or blocked\) in 2\."))
        xs = {name: page.locator(f"g.tfg-node[aria-label^='{name}']").bounding_box()["x"]
              for name in ("Provider policy", "Tool decisions", "Ask first")}
        assert xs["Provider policy"] < xs["Tool decisions"] < xs["Ask first"]
    finally:
        page.close()


def test_boxes_say_ran_acted_off_and_nothing_eligible(browser):
    api = GraphApi()
    page = browser.new_page()
    try:
        page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
        page.route("**/*", lambda route, request: _serve(route, request, api))
        page.goto(BASE + "/classic/trace")
        fwd = page.locator("g.tfg-node[aria-label^='Forward']")
        expect(fwd).to_be_visible()
        expect(fwd).to_contain_text("ran 10 of 10")
        expect(fwd).to_contain_text("acted 0")
        expect(fwd).to_contain_text("err 1")
        off = page.locator("g.tfg-node[aria-label^='Prompt scoring']")
        expect(off).to_contain_text("off")
        expect(off).to_contain_text("prompt scoring off")
        expect(off).to_have_attribute("aria-label", re.compile(r"To turn it on: .*prompt_scoring"))
        expect(page.locator("g.tfg-node[aria-label^='Dictionary']")).to_contain_text("ran, nothing eligible")
        expect(page.locator("g.tfg-node[aria-label^='Dictionary']")).to_have_attribute(
            "aria-label", re.compile(r"never touches tool output"))
        auto = page.locator("g.tfg-node[aria-label^='Auto cache']")
        expect(auto).not_to_contain_text("not active yet")
        expect(auto).to_have_attribute("aria-label", re.compile(r"cache_control breakpoints"))
    finally:
        page.close()


def test_every_stage_has_a_box_and_the_recording_group_sits_under_the_response_lane(browser):
    api = GraphApi()
    page = browser.new_page()
    try:
        page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
        page.route("**/*", lambda route, request: _serve(route, request, api))
        page.goto(BASE + "/classic/trace")
        expect(page.locator("g.tfg-node[aria-label^='Forward']")).to_be_visible()
        boxes = {}
        for cid, label, group, _phase in COMPONENTS:
            if group == "host" or cid in ("app", "llm_ext"):  # the recording row (drawn as its stages); span-SDK steps list in the step table, not the flow
                continue
            node = page.locator(f"g.tfg-node[aria-label^='{label}']").first
            expect(node).to_be_visible()
            boxes[cid] = node.bounding_box()
        expect(page.locator("svg text", has_text="where this request's data is written").first).to_be_visible()
        resp_y = boxes["usage_record"]["y"]
        for cid in RECORDING_COMPONENTS:
            assert boxes[cid]["y"] > resp_y, cid  # beneath the response lane
        x = [boxes[c]["x"] for c in ("provider_policy", "run_tracker", "tool_decisions")]
        assert x == sorted(x)
        x = [boxes[c]["x"] for c in ("runaway_guard", "rule_actions", "auto_cache", "forward")]
        assert x == sorted(x)
        # the response lane runs right to left: scan, tool calls, usage record
        x = [boxes[c]["x"] for c in ("usage_record", "tool_calls", "response_scan")]
        assert x == sorted(x)
    finally:
        page.close()
