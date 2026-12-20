"""Browser walkthrough of tool access (C3 R2 slice 2, spec 7.2, plan Task 12): an org admin registers a tool in a
schema (Account › Tools), a workspace member sees it withheld for want of a grant, the admin grants `read` on the
schema (Account › Catalogs) and the member's page then shows it allowed; the Access tab offers to register an
unregistered tool with the form prefilled; the policy switch states its consequence before it is applied. In local
mode the Tools pages say "Available in shared mode" and the navigation has no Tools item.

The bundle is served through Playwright request routing, as in test_workspace_browser.py; ToolsApi answers the tool
routes with the shapes of python/context_compiler/tool_access_api.py (and tool_access_store.py for the rows it
reads), the grant routes as catalog_api.py does. The verdict a real server asks cc-catalog for is modelled here from
the mock's grants (read or more on the schema or its catalog: allowed; browse: browse_only; none: no_grant)."""
from __future__ import annotations

import json
import re
import secrets
from urllib.parse import urlparse

import pytest

from test_shell_browser import BASE, NODES
from test_workspace_browser import WsApi, _hrefs, _open, _until, browser  # noqa: F401 - browser is a fixture

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

ASSET_ID = re.compile(r"^asset_[0-9a-f]{16}$")  # catalog_store.new_id("asset")
RANK = {"browse": 1, "read": 2, "content": 3, "manage": 4}
NODE = {n["id"]: n for n in NODES}
#: Workspaces bound to each catalog (WsApi binds cat_fin to ws_fin).
BOUND = {"cat_fin": [{"id": "ws_fin", "name": "Finance"}], "cat_sup": []}
ACKED = {"acked": 2, "pending": 0}
SEEN = "2026-10-19T09:41:00+00:00"
#: The ds/toolAccess.js policyLine texts.
ALLOW_LINE = "Unregistered tools are allowed: only registered tools are governed, and every other tool reaches the model."
WITHHOLD_LINE = "Unregistered tools are withheld: only registered tools a principal is granted reach the model."
#: Unregistered tools the proxies saw (tool_access_store.top_unregistered rows).
UNREGISTERED = [{"tool": "mcp__stripe__create_charge", "count": 5, "workspaces": 1, "last_seen": SEEN},
                {"tool": "lookup_invoice", "count": 2, "workspaces": 1, "last_seen": SEEN}]


class ToolsApi(WsApi):
    """WsApi plus the tool registry, tool access and tool policy routes, R1's grant routes, and a switchable signed-in
    user (`tester` the org admin, `alice` a workspace member)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.user, self.user_role = "tester", "admin"
        self.registrations: list = []  # tool_access_store.registrations rows
        self.grants: list = []  # catalog_store.list_grants rows
        self.policy = {"unregistered_tools": "allow", "updated_at": "2026-10-18T00:00:00+00:00", "updated_by": "tester"}
        self.version = 7
        self.decisions: list = []  # tool_access_store.workspace_access rows (newest first)
        #: Minute counts with no decision row: an unregistered tool that passed under `allow` (spec 3).
        self.passed = [{"tool": "mcp__stripe__create_charge", "outcome": "unregistered", "count": 5, "last_seen": SEEN}]
        self.acks = ACKED  # the replicas of a write that withdraws access
        self.seen: list = []  # the path of every /api call

    def as_member(self):
        self.user, self.user_role = "alice", "user"

    def as_admin(self):
        self.user, self.user_role = "tester", "admin"

    # ---- the verdict cc-catalog would give the signed-in user (a model, see the module docstring) ----

    def _verdict(self, reg) -> tuple:
        scopes = {reg["namespace_id"], reg["catalog_id"], "org_default"}
        best = max((RANK.get(g["privilege"], 0) for g in self.grants
                    if g["principal"] == self.user and g["scope"] in scopes), default=0)
        if best >= RANK["read"]:
            return "allowed", None
        return ("browse_only" if best else "no_grant"), 0

    def handle(self, route, request):
        path = urlparse(request.url).path
        method, j = request.method, self._json
        body = json.loads(request.post_data) if request.post_data else None
        self.seen.append(path)
        if path == "/api/auth/me":
            return j(route, {"authenticated": True, "username": self.user, "role": self.user_role})
        if path == "/api/catalog/context":
            return j(route, {"mode": self.mode, "user": self.user, "role": self.user_role,
                             "org_wide": self.user_role == "admin", "default_scope": "org_default"})
        if path == "/api/workspaces" and self.user != "tester":
            self.headers.append((path, request.headers.get("x-cc-workspace")))
            return j(route, {"workspaces": [{"id": "ws_fin", "name": "Finance", "ws_role": "user"}]})
        if path in ("/api/w/ws_fin/tools", "/api/w/ws_fin/tool-access"):
            self.headers.append((path, request.headers.get("x-cc-workspace")))
            if path.endswith("/tools"):
                rows = []
                for r in self.registrations:
                    if any(w["id"] == "ws_fin" for w in r["workspaces"]):
                        verdict, failed = self._verdict(r)
                        rows.append({"asset_id": r["asset_id"], "kind": r["kind"], "name": r["name"],
                                     "catalog_id": r["catalog_id"], "catalog_name": r["catalog"],
                                     "namespace_id": r["namespace_id"], "namespace_name": r["namespace"],
                                     "verdict": verdict, "chain_failed": failed})
                return j(route, {"tools": rows, "policy": {"unregistered_tools": self.policy["unregistered_tools"]},
                                 "policy_version": self.version})
            counts: dict = {}
            for d in self.decisions:
                n, last = counts.get((d["tool"], d["outcome"]), (0, d["created_at"]))
                counts[(d["tool"], d["outcome"])] = (n + 1, max(last, d["created_at"]))
            own = [d for d in self.decisions if d["principal_id"] == self.user]
            return j(route, {"counts": self.passed + [{"tool": t, "outcome": o, "count": n, "last_seen": last}
                                                      for (t, o), (n, last) in sorted(counts.items())],
                             "rows": own, "rows_scope": "own"})
        if path == "/api/account/tools" and method == "GET":
            return j(route, {"tools": [{**r, "governs": True} for r in self.registrations], "skipped": []})
        if path == "/api/account/tools" and method == "POST":
            self.writes.append((method, path, body))
            ns = NODE[body["namespace_id"]]
            cat = NODE[ns["parent"]]
            aid = "asset_" + secrets.token_hex(8)
            self.registrations.append({
                "asset_id": aid, "kind": body["kind"], "name": body["name"], "description": body["description"],
                "namespace_id": ns["id"], "namespace": ns["name"], "catalog_id": cat["id"], "catalog": cat["name"],
                "created_at": "2026-10-19T10:00:00+00:00", "created_by": self.user, "workspaces": BOUND[cat["id"]]})
            self.registrations.sort(key=lambda r: (r["name"], r["asset_id"]))
            self.version += 1
            return j(route, {"ok": True, "asset_id": aid, "replicas": self.acks})
        if path == "/api/account/tool-access":
            return j(route, {"counts": [{"workspace": "ws_fin", "tool": "mcp__stripe__create_charge",
                                         "outcome": "unregistered", "count": 5, "last_seen": SEEN},
                                        {"workspace": "ws_fin", "tool": "refund_payment", "outcome": "withheld",
                                         "count": 3, "last_seen": SEEN}],
                             "unregistered": UNREGISTERED})
        if path == "/api/account/tool-policy":
            if method == "GET":
                return j(route, self.policy)
            self.writes.append((method, path, body))
            changed = body["unregistered_tools"] != self.policy["unregistered_tools"]
            if changed:
                self.policy = {"unregistered_tools": body["unregistered_tools"],
                               "updated_at": "2026-10-19T10:05:00+00:00", "updated_by": self.user}
                self.version += 1
            withdrew = changed and body["unregistered_tools"] == "withhold"
            return j(route, {**self.policy, "changed": changed, **({"replicas": self.acks} if withdrew else {})})
        if path == "/api/admin/catalog/grants":
            if method == "GET":
                return j(route, {"grants": self.grants})
            if method == "PUT":
                self.writes.append((method, path, body))
                self.grants = [g for g in self.grants if (g["principal"], g["scope"]) != (body["principal"], body["scope"])]
                self.grants.append({"principal": body["principal"], "scope": body["scope"],
                                    "privilege": body["privilege"], "granted_at": "2026-10-19T10:02:00+00:00",
                                    "granted_by": self.user})
                self.version += 1
                return j(route, {"ok": True})  # a raise withdraws nothing: no replicas (catalog_api.answer)
        return super().handle(route, request)


def _decision(i: int, created_at: str) -> dict:
    """A tool_access_store.workspace_access row: alice's request carried refund_payment, which was withheld."""
    return {"id": i, "created_at": created_at, "request_id": f"00000000-0000-4000-8000-00000000010{i}",
            "run_id": None, "principal_id": "alice", "chain": ["alice"], "phase": "request", "tool": "refund_payment",
            "asset_id": None, "outcome": "withheld", "reason": "no_grant", "chain_failed": 0, "policy_version": 8}


def _member_row(page):
    return page.get_by_test_id("ws-tools-registered").locator("tbody tr", has_text="refund_payment")


# ---- shared mode: register, withheld, grant, allowed ----

def test_register_then_grant_read_turns_a_withheld_tool_allowed(browser):
    api = ToolsApi()
    admin, admin_errors = _open(browser, api, "/account/tools")
    reg = admin.get_by_test_id("account-tools-registry")
    expect(reg).to_contain_text("No tools registered")

    reg.get_by_role("button", name="+ Register tool").click()
    dlg = admin.get_by_test_id("create-dialog")
    dlg.get_by_label("Schema").select_option(label="Finance › Payroll")
    expect(dlg.get_by_label("Kind")).to_have_value("tool")
    dlg.get_by_label("Name").fill("refund_payment")
    dlg.get_by_label("Description").fill("Refunds a card payment")
    dlg.get_by_role("button", name="Register").click()
    expect(admin.get_by_test_id("action-status")).to_have_text("Withheld on all proxies")
    assert [b for m, p, b in api.writes if (m, p) == ("POST", "/api/account/tools")] == [
        {"namespace_id": "ns_payroll", "kind": "tool", "name": "refund_payment", "description": "Refunds a card payment"}]
    assert ASSET_ID.match(api.registrations[0]["asset_id"])
    row = reg.locator("tbody tr", has_text="refund_payment")
    expect(row).to_contain_text("Finance › Payroll")
    expect(row).to_contain_text("governs")

    # A member of ws_fin (bound to the Finance catalog) has no grant on the schema yet.
    api.as_member()
    api.decisions = [_decision(3, "2026-10-19T10:01:30+00:00"), _decision(2, "2026-10-19T10:01:20+00:00"),
                     _decision(1, "2026-10-19T10:01:10+00:00")]
    member, member_errors = _open(browser, api, "/w/ws_fin/tools")
    expect(_member_row(member)).to_contain_text("withheld — no grant")
    expect(_member_row(member)).to_contain_text("Finance › Payroll")
    expect(member.get_by_test_id("ws-tools-registered").get_by_test_id("tool-policy-line")).to_have_text(ALLOW_LINE)

    # Page counts equal decision rows: the withheld count is the number of decision rows listed. The unregistered
    # tool that passed under `allow` is not withheld, so the table leaves it out.
    withheld = member.get_by_test_id("ws-tools-withheld").locator("tbody tr", has_text="refund_payment")
    expect(withheld).to_have_count(1)
    expect(member.get_by_test_id("ws-tools-withheld").locator("tbody tr")).to_have_count(1)
    expect(member.get_by_test_id("ws-tools-withheld")).not_to_contain_text("mcp__stripe__create_charge")
    expect(withheld.locator("td").nth(2)).to_have_text(str(len(api.decisions)))
    decisions = member.get_by_test_id("ws-tools-decisions")
    expect(decisions).to_contain_text("My decisions")
    expect(decisions.locator("tbody tr", has_text="refund_payment")).to_have_count(len(api.decisions))
    expect(decisions.locator("tbody tr").first).to_contain_text("no grant")
    assert {h for p, h in api.headers if p.startswith("/api/w/ws_fin/tool")} == {"ws_fin"}

    # The admin grants read on the schema in Account › Catalogs.
    api.as_admin()
    admin.goto(BASE + "/account/catalogs/cat_fin/permissions")
    admin.get_by_role("button", name="+ Grant").click()
    dlg = admin.get_by_test_id("create-dialog")
    dlg.get_by_label("User or group").select_option("alice")
    dlg.get_by_label("On").select_option("ns_payroll")
    expect(dlg.get_by_label("Privilege")).to_have_value("read")
    dlg.get_by_role("button", name="Grant").click()
    expect(admin.get_by_test_id("create-dialog")).to_have_count(0)
    assert api.writes[-1] == ("PUT", "/api/admin/catalog/grants",
                              {"principal": "alice", "scope": "ns_payroll", "privilege": "read"})
    expect(admin.locator("tbody tr", has_text="alice")).to_contain_text("Finance › Payroll")

    # The member reloads: allowed, and no longer withheld.
    api.as_member()
    member.reload()
    expect(_member_row(member).get_by_text("allowed", exact=True)).to_be_visible()
    expect(_member_row(member)).not_to_contain_text("withheld")
    assert admin_errors == [] and member_errors == []
    admin.close()
    member.close()


# ---- Account › Tools › Access: register an unregistered tool, prefilled ----

def test_access_tab_offers_register_prefilled_for_an_unregistered_tool(browser):
    api = ToolsApi()
    page, errors = _open(browser, api, "/account/tools/access")
    access = page.get_by_test_id("account-tools-access")
    expect(access.locator("tbody tr", has_text="refund_payment")).to_contain_text("withheld")
    unreg = page.get_by_test_id("account-tools-unregistered")
    for u in UNREGISTERED:
        expect(unreg.locator("tbody tr", has_text=u["tool"])).to_contain_text(str(u["count"]))

    # A plain tool registers itself.
    unreg.get_by_role("button", name="Register lookup_invoice").click()
    dlg = page.get_by_test_id("create-dialog")
    expect(dlg.get_by_label("Kind")).to_have_value("tool")
    expect(dlg.get_by_label("Name")).to_have_value("lookup_invoice")
    dlg.get_by_role("button", name="Cancel").click()
    expect(page.get_by_test_id("create-dialog")).to_have_count(0)

    # An MCP tool registers its server; the server could not read the proxies' acknowledgements (pending -1).
    api.acks = {"acked": 0, "pending": -1}
    unreg.get_by_role("button", name="Register mcp__stripe__create_charge").click()
    dlg = page.get_by_test_id("create-dialog")
    expect(dlg.get_by_label("Kind")).to_have_value("mcp_server")
    expect(dlg.get_by_label("Name")).to_have_value("stripe")
    dlg.get_by_label("Schema").select_option("ns_tier1")
    dlg.get_by_role("button", name="Register").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Saved; proxy acknowledgements could not be read")
    assert [b for m, p, b in api.writes if (m, p) == ("POST", "/api/account/tools")] == [
        {"namespace_id": "ns_tier1", "kind": "mcp_server", "name": "stripe", "description": ""}]
    assert errors == []
    page.close()


# ---- Account › Tools › Policy: the switch states its consequence ----

def test_policy_switch_shows_its_consequence_then_applies(browser):
    api = ToolsApi()
    page, errors = _open(browser, api, "/account/tools/policy")
    pol = page.get_by_test_id("account-tools-policy")
    expect(pol.get_by_test_id("tool-policy-line")).to_have_text(ALLOW_LINE)
    expect(pol.get_by_label("Allow")).to_be_checked()

    pol.get_by_label("Withhold").click()
    confirm = page.get_by_test_id("confirm-dialog")
    expect(confirm).to_contain_text(WITHHOLD_LINE)
    assert [w for w in api.writes if w[1] == "/api/account/tool-policy"] == [], "nothing is written before confirming"
    expect(pol.get_by_label("Allow")).to_be_checked()
    confirm.get_by_role("button", name="Withhold").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Withheld on all proxies")
    assert api.writes[-1] == ("PUT", "/api/account/tool-policy", {"unregistered_tools": "withhold"})
    expect(pol.get_by_test_id("tool-policy-line")).to_have_text(WITHHOLD_LINE)
    expect(pol.get_by_label("Withhold")).to_be_checked()

    # Back to allow: nothing is withdrawn, so no proxies are waited for.
    pol.get_by_label("Allow").click()
    confirm = page.get_by_test_id("confirm-dialog")
    expect(confirm).to_contain_text(ALLOW_LINE)
    confirm.get_by_role("button", name="Allow").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Policy changed")
    expect(pol.get_by_test_id("tool-policy-line")).to_have_text(ALLOW_LINE)

    # A member's workspace page states the org policy too.
    api.policy["unregistered_tools"] = "withhold"
    api.as_member()
    member, member_errors = _open(browser, api, "/w/ws_fin/tools")
    expect(member.get_by_test_id("ws-tools-registered").get_by_test_id("tool-policy-line")).to_have_text(WITHHOLD_LINE)
    assert "/w/ws_fin/tools" in _hrefs(member), "the workspace navigation lists Tools"
    assert errors == [] and member_errors == []
    page.close()
    member.close()


# ---- local mode: no Tools pages, no Tools item ----

@pytest.mark.parametrize("path,testid", [("/tools", "tools-unavailable"), ("/account/tools", "account-unavailable"),
                                         ("/w/ws_default/tools", "tools-unavailable")])
def test_local_mode_tools_pages_are_available_in_shared_mode_only(browser, path, testid):
    api = ToolsApi(mode="local")
    page, errors = _open(browser, api, path)
    expect(page.get_by_test_id(testid)).to_contain_text("Available in shared mode")
    _until(page, lambda: len(_hrefs(page)) > 0, "the local navigation to render")
    assert "/settings" in _hrefs(page), "the local navigation is rendered"
    assert [h for h in _hrefs(page) if "tools" in h] == []
    assert "/api/catalog/context" in api.seen
    assert not any(p.startswith(("/api/w/", "/api/account/tool")) for p in api.seen)
    assert errors == []
    page.close()
