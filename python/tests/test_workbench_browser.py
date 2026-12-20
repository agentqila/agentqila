"""Built dashboard, intercepted reads only. No live dashboard, DB or model calls.

Build: cd dashboard; npx vite build --outDir ../.tmp/workbench-ui-build
Run with CC_WORKBENCH_UI_BUNDLE pointing at that directory.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlparse

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
from test_console_walkthrough_browser import WalkApi, FIXTURE, RUN, _open  # noqa: E402
import test_shell_browser as shell  # noqa: E402
from test_workbench import capture, provider, reviewed  # noqa: E402,F401
from context_compiler import workbench as wb  # noqa: E402

pytestmark = pytest.mark.browser
A = "00000000-0000-4000-8000-000000000001"
B = "00000000-0000-4000-8000-000000000002"


class WorkbenchApi(WalkApi):
    def __init__(self):
        super().__init__(json.loads(FIXTURE.read_text()))
        self.comparisons = []
        self.hold = False
        self.pending = []
        self.calls = []
        self.mode = "data"

    def handle(self, route, request):
        self.calls.append((request.method, request.url))
        if urlparse(request.url).path == f"/api/runs/{RUN}/flight-recorder":
            if self.mode == "error":
                return route.fulfill(status=503, content_type="application/json", body='{}')
            body = {"requests":[]}
            if self.mode != "no_data":
                body["requests"] = [{"request_id":B,"run_id":RUN,"messages":[{"position":0,"role":"user","blocks":1}],
                    "stages":[],"tools":[{"kind":"result","evidence":"client_reported","outcome":"reported_result"}],
                    "policies":[{"trigger":"tool_result","outcome":"done","rule_version":2,"history_available":False}],"usage":[]}]
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        if urlparse(request.url).path == f"/api/trace/request/{B}":
            return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "request_id": B, "run_id": RUN, "components": [], "steps": [], "usage": {}}))
        if urlparse(request.url).path in ("/api/context-diff", "/api/context-diff/previous"):
            self.comparisons.append(request.headers.get("x-cc-workspace"))
            if self.hold:
                self.pending.append(route)
                return
            if self.mode == "no_data":
                return route.fulfill(status=200, content_type="application/json", body='{"verdict":"no data","notes":[]}')
            if self.mode == "error":
                return route.fulfill(status=503, content_type="application/json", body='{"error":"unavailable"}')
            body = {"request_a": A, "request_b": B, "verdict": "suspected context problem", "outcome_a": "delivered", "outcome_b": "not confirmed delivered",
                    "notes": [], "stages_a": [], "stages_b": [{"component": "compress", "action": "changed", "tokens_before": 10, "tokens_after": 3}],
                    "rows": [{"unit_id": "u1", "position": "0", "kind": "file", "suspected": True,
                              "a": {"est_tokens_before": 10, "est_tokens_after": 10, "action": "kept"},
                              "b": {"est_tokens_before": 10, "est_tokens_after": 3, "action": "changed"}}]}
            if self.mode == "receipts":
                body["rows"][0]["b"]["compiler_receipts"] = {"origin":"process_cache", "reverted":True,
                    "passes":[{"pass":"whitespace_norm", "before_tokens":10, "after_tokens":8,
                               "changed_nodes":1, "removed_nodes":0}]}
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        return super().handle(route, request)


@pytest.fixture
def ui(monkeypatch):
    bundle = Path(os.environ.get("CC_WORKBENCH_UI_BUNDLE", ".tmp/workbench-ui-build")).resolve()
    if not (bundle / "index.html").is_file():
        pytest.skip("build the workbench dashboard bundle first")
    monkeypatch.setattr(shell, "STATIC", bundle)
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


def test_context_diff_scoped_read_and_local_report_without_upload(ui, capture, provider):
    api = WorkbenchApi()
    page, errors = _open(ui, api, "/w/ws_fin/quality/setups")
    try:
        panel = page.get_by_test_id("workbench-investigation")
        sync_api.expect(panel).to_contain_text("Content is not captured here")
        assert not api.comparisons
        panel.get_by_label("Baseline request A").fill(A)
        panel.get_by_label("Suspected request B").fill(B)
        panel.get_by_role("button", name="Compare context", exact=True).click()
        sync_api.expect(panel.get_by_test_id("context-diff-result")).to_contain_text("suspected context problem")
        sync_api.expect(panel).to_contain_text("not confirmed delivered")
        sync_api.expect(panel).to_contain_text("Diagnostic reproduction, not exact replay")
        assert api.comparisons == ["ws_fin"]
        panel.locator("summary").click()
        capture["endpoint"] = provider[0]
        case, review, key = reviewed(capture)
        report = wb.experiment(case, review, key, allow_content=True, allow_model_calls=True)
        before_comparisons = len(api.comparisons)
        panel.get_by_label("Local experiment report").set_input_files({"name": "test.workbench-report.json", "mimeType": "application/json", "buffer": json.dumps(report).encode()})
        sync_api.expect(panel.get_by_test_id("investigation-report")).to_contain_text("Candidate improved this case")
        sync_api.expect(panel).to_contain_text("Insufficient evidence for production promotion")
        # The shell may poll while a local file is read. Import must issue no
        # comparison or mutation; unrelated background GETs are permitted.
        assert len(api.comparisons) == before_comparisons
        assert all(method == "GET" for method, _ in api.calls)
        assert not [error for error in errors if error.startswith("pageerror")]
        if os.environ.get("CC_WORKBENCH_SCREENSHOT"):
            page.set_viewport_size({"width": 1600, "height": 1800})
            panel.screenshot(path=os.environ["CC_WORKBENCH_SCREENSHOT"], animations="disabled")
    finally:
        page.close()


def test_edit_invalidates_inflight_comparison_and_bad_report_is_explicit(ui):
    api = WorkbenchApi()
    api.hold = True
    page, errors = _open(ui, api, "/w/ws_fin/quality/setups")
    try:
        panel = page.get_by_test_id("workbench-investigation")
        panel.get_by_label("Baseline request A").fill(A)
        panel.get_by_label("Suspected request B").fill(B)
        panel.get_by_role("button", name="Compare context", exact=True).click()
        sync_api.expect(panel).to_contain_text("Loading context metadata")
        for _ in range(100):
            if api.pending:
                break
            page.wait_for_timeout(20)
        assert len(api.pending) == 1
        panel.get_by_label("Suspected request B").fill("edited")
        sync_api.expect(panel).to_contain_text("Content is not captured here")
        api.pending[0].fulfill(status=200, content_type="application/json", body='{"verdict":"stale comparison","rows":[]}')
        page.wait_for_timeout(100)
        assert "stale comparison" not in panel.inner_text()
        panel.get_by_role("button", name="Compare context", exact=True).click()
        sync_api.expect(panel).to_contain_text("Enter two valid request UUIDs")
        panel.locator("summary").click()
        panel.get_by_label("Local experiment report").set_input_files({"name": "bad.json", "mimeType": "application/json", "buffer": b'{"output":"private prompt"}'})
        sync_api.expect(panel.get_by_role("alert")).to_contain_text("Could not read this report")
        assert "private prompt" not in panel.inner_text()
        assert not [error for error in errors if error.startswith("pageerror")]
    finally:
        page.close()


def test_missing_data_error_and_retry_are_actionable(ui):
    api = WorkbenchApi()
    api.mode = "no_data"
    page, _ = _open(ui, api, "/w/ws_fin/quality/setups")
    try:
        panel = page.get_by_test_id("workbench-investigation")
        panel.get_by_label("Baseline request A").fill(A)
        panel.get_by_label("Suspected request B").fill(B)
        button = panel.get_by_role("button", name="Compare context", exact=True)
        button.click()
        sync_api.expect(panel).to_contain_text("No context comparison is available")
        api.mode = "error"
        button.click()
        sync_api.expect(panel).to_contain_text("Check workspace access")
        api.mode = "data"
        button.click()
        sync_api.expect(panel.get_by_test_id("context-diff-result")).to_contain_text("suspected context problem")
    finally:
        page.close()


def test_selected_trace_compares_previous_without_typing_baseline(ui):
    api = WorkbenchApi()
    page, errors = _open(ui, api, f"/w/ws_fin/runs/{RUN}?tab=trace&request={B}")
    try:
        button = page.get_by_role("button", name="Compare with previous turn", exact=True)
        sync_api.expect(button).to_be_visible()
        assert not api.comparisons
        button.click()
        panel = page.get_by_test_id("workbench-investigation")
        sync_api.expect(panel.get_by_test_id("context-diff-result")).to_contain_text("suspected context problem")
        sync_api.expect(panel.get_by_label("Baseline request A")).to_have_value(A)
        sync_api.expect(panel.get_by_label("Suspected request B")).to_have_value(B)
        sync_api.expect(panel).to_contain_text("Compiler pass receipts unavailable")
        assert api.comparisons == ["ws_fin"]
        assert any("/api/context-diff/previous?" in url for _, url in api.calls)
        assert not [error for error in errors if error.startswith("pageerror")]
    finally:
        page.close()


def test_compiler_receipts_show_cached_and_reverted_provenance(ui):
    api = WorkbenchApi()
    api.mode = "receipts"
    page, errors = _open(ui, api, "/w/ws_fin/quality/setups")
    try:
        panel = page.get_by_test_id("workbench-investigation")
        panel.get_by_label("Baseline request A").fill(A)
        panel.get_by_label("Suspected request B").fill(B)
        panel.get_by_role("button", name="Compare context", exact=True).click()
        panel.get_by_text("Compiler: process_cache; candidate reverted", exact=True).click()
        sync_api.expect(panel).to_contain_text("whitespace_norm: 10 → 8 tokens; 1 nodes changed, 0 removed")
        sync_api.expect(panel).to_contain_text("Compiler pass receipts unavailable")
        assert not [error for error in errors if error.startswith("pageerror")]
    finally:
        page.close()


def test_flight_recorder_positive_empty_error_and_retry(ui):
    api = WorkbenchApi()
    page, errors = _open(ui, api, f"/w/ws_fin/runs/{RUN}?tab=trace&view=flight")
    try:
        panel = page.get_by_test_id("flight-recorder")
        sync_api.expect(panel).to_contain_text("client_reported")
        sync_api.expect(panel).to_contain_text("historical revision unavailable")
        api.mode = "no_data"
        panel.get_by_role("button", name="Refresh flight recorder").click()
        sync_api.expect(panel).to_contain_text("No flight-recorder metadata is available")
        api.mode = "error"
        panel.get_by_role("button", name="Refresh flight recorder").click()
        sync_api.expect(panel).to_contain_text("Could not read flight-recorder metadata")
        api.mode = "data"
        panel.get_by_role("button", name="Refresh flight recorder").click()
        sync_api.expect(panel).to_contain_text("client_reported")
        assert not [e for e in errors if e.startswith("pageerror")]
        assert all(method == "GET" for method, _ in api.calls)
    finally:
        page.close()
