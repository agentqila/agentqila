"""Real encrypted PostgreSQL API behind the built dashboard; no live application or cloud calls."""
import json
import os
from urllib.parse import urlparse

import pytest
from _scratch_pg import requires_postgres
from test_workflow_api_pg import api, dsn  # noqa: F401
from test_workbench_browser import ui  # noqa: F401
from test_console_walkthrough_browser import WalkApi, FIXTURE, _open

sync_api = pytest.importorskip("playwright.sync_api")
pytestmark = [requires_postgres, pytest.mark.browser]


class WorkflowApi(WalkApi):
    def __init__(self, backend):
        super().__init__(json.loads(FIXTURE.read_text()))
        self.backend, self.actor = backend, "author"

    def handle(self, route, request):
        u = urlparse(request.url)
        if u.path.startswith("/api/workbench/workflows"):
            headers = {"x-test-user": self.actor, "x-test-role": "admin", "x-test-workspace": request.headers.get("x-cc-workspace", "ws_fin")}
            response = self.backend.request(request.method, u.path + ("?" + u.query if u.query else ""),
                headers=headers, json=json.loads(request.post_data) if request.post_data else None)
            return route.fulfill(status=response.status_code, content_type="application/json", body=response.text)
        return super().handle(route, request)


def test_prompt_response_revisions_review_and_reload(ui, api):
    backend, _, _ = api
    bridge = WorkflowApi(backend)
    page, errors = _open(ui, bridge, "/w/ws_fin/quality/setups")
    try:
        panel = page.get_by_test_id("workflow-history")
        panel.locator("summary").first.click()
        panel.get_by_role("button", name="Create workflow", exact=True).click()
        panel.get_by_label("User prompt", exact=True).fill("private workflow prompt alpha")
        editor = panel.get_by_label("Complete workflow snapshot", exact=False)
        draft = json.loads(editor.input_value())
        draft["messages"].append({"role": "assistant", "content": "private workflow response beta"})
        editor.fill(json.dumps(draft))
        panel.get_by_role("checkbox").check()
        panel.get_by_role("button", name="Save new revision", exact=True).click()
        sync_api.expect(panel).to_contain_text("Immutable revision saved")
        panel.get_by_role("button", name="Reveal / edit revision 1", exact=True).click()
        sync_api.expect(panel.get_by_label("User prompt", exact=True)).to_have_value("private workflow prompt alpha")
        assert "private workflow response beta" in editor.input_value()
        bridge.actor = "reviewer"
        panel.get_by_role("button", name="Approve selected revision as a distinct reviewer").click()
        sync_api.expect(panel).to_contain_text("Revision approved")
        panel.get_by_label("User prompt", exact=True).fill("private workflow prompt revised")
        panel.get_by_role("checkbox").check()
        panel.get_by_role("button", name="Save new revision", exact=True).click()
        sync_api.expect(panel).to_contain_text("Revision 2:")
        panel.get_by_role("button", name="Reveal / edit revision 2", exact=True).click()
        sync_api.expect(panel.get_by_label("User prompt", exact=True)).to_have_value("private workflow prompt revised")
        panel.get_by_label("Compare against revision").select_option(label="Revision 1")
        panel.get_by_role("button", name="Compare revision changes", exact=True).click()
        sync_api.expect(panel.locator("pre")).to_contain_text("/messages/0")
        assert page.evaluate("JSON.stringify(localStorage)").find("private workflow") == -1
        assert page.evaluate("JSON.stringify(sessionStorage)").find("private workflow") == -1
        page.reload()
        panel = page.get_by_test_id("workflow-history")
        panel.locator("summary").first.click()
        assert "private workflow" not in panel.inner_text()
        panel.get_by_role("button", name="Load workflow history", exact=True).click()
        sync_api.expect(panel.get_by_label("Stored workflow")).to_be_visible()
        options = panel.get_by_label("Stored workflow").locator("option").all()
        panel.get_by_label("Stored workflow").select_option(options[1].get_attribute("value"))
        panel.get_by_role("button", name="Reveal / edit revision 2", exact=True).click()
        sync_api.expect(panel.get_by_label("User prompt", exact=True)).to_have_value("private workflow prompt revised")
        if os.environ.get("CC_WORKFLOW_SCREENSHOT"):
            page.set_viewport_size({"width": 1600, "height": 2000})
            panel.screenshot(path=os.environ["CC_WORKFLOW_SCREENSHOT"], animations="disabled")
        assert not [e for e in errors if e.startswith("pageerror")]
    finally:
        page.close()
