"""Browser walkthrough of the Catalog Explorer (C3 R2 slice 3, spec 6 and 11 "Browser", plan Task 6): local mode
renders the explorer at its URLs with breadcrumbs; inside a workspace the tree expands, filters and answers the
keyboard, a search hit opens the asset, a browse-only node shows no tabs, Permissions shows only with `can_manage`, an
org admin registers a prompt (R1's route) and a tool (slice 2's route, "Withheld on all proxies"), a new catalog is
bound to the workspace, and the Tool access column and Usage tab show slice 2's answers; every asset is within three
clicks or one search; every existing URL still renders. The perf checks of spec 10 (first paint, filter, first-paint
rows over a 1,051-node tree) are marked `perf`, print the median of 3 loads and assert only under CC_PERF_GATES=1.

The bundle is served through Playwright request routing, as in test_workspace_browser.py. ExplorerApi answers the
catalog routes as python/context_compiler/catalog_api.py does (same fields, same status codes and error bodies), the
tool routes as tool_access_api.py does, from a small world: the decisions a real server asks cc-catalog for
(effective, decide, ws_decide, tree, the workspace view) are modelled here after crates/cc-catalog (access.rs,
workspace.rs) for single principals. Slice 2's tool verdict is modelled after cc-catalog's tool_filter / server_filter
(slice 2 spec 5.2): a registration group passes when some registration passes `ws_decide(read)`; a server needs every
group governing one of its tools."""
from __future__ import annotations

import json
import os
import re
import statistics
from urllib.parse import parse_qs, urlparse

import pytest
import test_workspace_browser
from test_shell_browser import BASE, EXISTING, _serve
from test_workspace_browser import PROXY_URL, R1_REDIRECTS, WsApi, _open, _until

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser
browser = test_workspace_browser.browser  # the module-scoped Chromium fixture

ORG = "org_default"
RANK = {"browse": 1, "read": 2, "content": 3, "manage": 4}
PRIV = {v: k for k, v in RANK.items()}
CEILING = {"admin": "manage", "operator": "content", "viewer": "read"}
CAP = {"read_write": "manage", "read_only": "content"}  # BindingAccess::cap
KIND_ORDER = {"org": 0, "catalog": 1, "namespace": 2}
NODE_ID = re.compile(r"^(org|cat|ns)_[a-z0-9_]{1,44}$")  # catalog_api.NODE_ID
ASSET_ID = re.compile(r"^asset_[0-9a-f]{16}$")  # catalog_store.ASSET_ID
ASSET_KINDS = ("agent", "skill", "mcp_server", "dataset", "policy", "prompt", "tool", "context_pack", "a2ui_catalog")
TOOL_KINDS = ("tool", "mcp_server")
WS_NAMES = {"ws_fin": "Finance", "ws_default": "Default"}
AT = "2026-10-19T09:00:00+00:00"

REFUND, AGENT, PAYSLIP, STRIPE = ("asset_3f9a1c2d4e5b6a70", "asset_00000000000000b2", "asset_00000000000000b3",
                                  "asset_00000000000000b4")
MACRO, WIDGETS, SALARY = "asset_00000000000000b5", "asset_00000000000000b6", "asset_00000000000000c1"
PAYOUT = "asset_00000000000000b7"  # a `tool` named mcp__stripe__payout in Tier 1: it governs one of stripe's tools
GROUP = "grp_0123456789abcdef"
#: Slice 2's 7-day minute counts in ws_fin (tool_access_store.workspace_access "counts").
COUNTS = [{"tool": "refund_payment", "outcome": "allowed", "count": 12, "last_seen": AT},
          {"tool": "refund_payment", "outcome": "withheld", "count": 4, "last_seen": AT},
          {"tool": "mcp__stripe__create_charge", "outcome": "allowed", "count": 3, "last_seen": AT},
          {"tool": "lookup_invoice", "outcome": "unregistered", "count": 2, "last_seen": AT}]


def _n(nid, kind, name, parent):
    return {"id": nid, "kind": kind, "name": name, "parent": parent}


def _a(aid, kind, name, ns, description=""):
    return {"id": aid, "kind": kind, "name": name, "description": description, "namespace_id": ns,
            "created_at": AT, "created_by": "tester"}


class World:
    """The rows a server would read: nodes, assets, bindings, grants, members, run totals."""

    def __init__(self, nodes, assets, bindings, grants, members, runs=None, kinds=None):
        self.nodes = {n["id"]: n for n in nodes}
        self.assets = list(assets)
        self.bindings = bindings  # {ws: {catalog: access}}
        self.grants = grants  # [{principal, scope, privilege, granted_at, granted_by}]
        self.members = members  # {ws: {principal}}
        self.runs = runs or {}  # {ns: (runs, month_usd, budget_usd)}
        self.kinds = kinds or {}  # cc_principals kind by id (user when absent)


def small_world() -> World:
    nodes = [_n(ORG, "org", "Organization", None),
             _n("cat_fin", "catalog", "Finance", ORG), _n("ns_payroll", "namespace", "Payroll", "cat_fin"),
             _n("ns_payments", "namespace", "payments", "cat_fin"),
             _n("cat_sup", "catalog", "Support", ORG), _n("ns_tier1", "namespace", "Tier 1", "cat_sup"),
             _n("cat_hr", "catalog", "HR", ORG), _n("ns_people", "namespace", "People", "cat_hr")]
    assets = [_a(REFUND, "tool", "refund_payment", "ns_payments", "Issues a refund through the payments API"),
              _a(STRIPE, "mcp_server", "stripe", "ns_payments", "Stripe MCP server"),
              _a(AGENT, "agent", "payroll_agent", "ns_payroll", "Runs the payroll month end"),
              _a(PAYSLIP, "prompt", "payslip_prompt", "ns_payroll", "Explains a payslip"),
              _a(MACRO, "prompt", "tier_macro", "ns_tier1", "Tier one macro"),
              _a(WIDGETS, "a2ui_catalog", "support_widgets", "ns_tier1"),
              _a(PAYOUT, "tool", "mcp__stripe__payout", "ns_tier1", "Stripe payouts, registered on their own"),
              _a(SALARY, "prompt", "salary_prompt", "ns_people", "Salary bands")]
    grants = [{"principal": "alice", "scope": "cat_fin", "privilege": "read", "granted_at": AT, "granted_by": "tester"},
              {"principal": "alice", "scope": "cat_sup", "privilege": "browse", "granted_at": AT,
               "granted_by": "tester"},
              {"principal": GROUP, "scope": "ns_payroll", "privilege": "content", "granted_at": AT,
               "granted_by": "tester"}]
    return World(nodes, assets, {"ws_fin": {"cat_fin": "read_write", "cat_sup": "read_only"},
                                 "ws_default": {"cat_hr": "read_write"}},
                 grants, {"ws_fin": {"alice"}, "ws_default": set()},
                 runs={"ns_payroll": (3, 4.5, 100.0), "ns_payments": (7, 12.25, None), "ns_tier1": (1, 0.5, None)},
                 kinds={GROUP: "group"})


# ---- cc-catalog, modelled (single principals) ----

def _lineage(w: World, nid: str) -> list:
    out, cur = [], w.nodes.get(nid)
    while cur is not None:
        out.append(cur["id"])
        cur = w.nodes.get(cur["parent"]) if cur["parent"] else None
    return out


def effective(w: World, mode: str, user: str, role: str, nid: str) -> dict:
    """access.rs effective: {privilege, source, capped}."""
    none = {"privilege": None, "source": None, "capped": False}
    ceil = CEILING.get(role)
    if ceil is None:
        return none
    if mode == "local":
        return {"privilege": ceil, "source": {"kind": "local_mode"}, "capped": False}
    if nid not in w.nodes:
        return none
    if role == "admin":
        return {"privilege": "manage", "source": {"kind": "role_admin"}, "capped": False}
    lineage = _lineage(w, nid)
    mine = [g for g in w.grants if g["principal"] == user and g["scope"] in lineage]
    if not mine:
        return none
    g = min(mine, key=lambda g: (-RANK[g["privilege"]], lineage.index(g["scope"])))
    return {"privilege": PRIV[min(RANK[g["privilege"]], RANK[ceil])],
            "source": {"kind": "grant", "on": g["scope"], "granted": g["privilege"]},
            "capped": RANK[g["privilege"]] > RANK[ceil]}


def decide(w: World, mode: str, user: str, role: str, nid: str, need: str) -> dict:
    """access.rs decide: {allowed, reason, effective}."""
    eff = effective(w, mode, user, role, nid)
    p, src = eff["privilege"], eff["source"]
    if p is not None and src is not None and RANK[p] >= RANK[need]:
        reason = {"local_mode": "local_mode", "role_admin": "role_admin", "grant": "grant"}[src["kind"]]
    elif mode == "shared" and nid not in w.nodes:
        reason = "unknown_scope"
    elif p == "browse":
        reason = "browse_only"
    elif p is not None:
        reason = "insufficient"
    else:
        reason = "no_grant"
    return {"allowed": reason in ("local_mode", "role_admin", "grant"), "reason": reason, "effective": eff}


def ws_decide(w: World, user: str, role: str, ws: str, scope: str, need: str) -> dict:
    """workspace.rs ws_decide (shared mode, one principal): {allowed, reason, effective, chain_failed}."""
    def answer(reason, eff):
        ok = reason in ("local_mode", "org_admin", "grant")
        return {"allowed": ok, "reason": reason, "effective": eff, "chain_failed": None if ok else 0}
    if ws not in w.bindings:
        return answer("unknown_workspace", None)
    admin = role == "admin"
    if not admin and user not in w.members.get(ws, set()):
        return answer("not_member", None)
    if scope not in w.nodes:
        return answer("unknown_scope", None)
    node = w.nodes[scope]
    cat = scope if node["kind"] == "catalog" else (node["parent"] if node["kind"] == "namespace" else None)
    access = w.bindings[ws].get(cat) if cat else None
    if access is None:
        return answer("not_bound", None)
    cap = RANK[CAP[access]]
    if admin:
        p = min(RANK["manage"], cap)
        eff = {"privilege": PRIV[p], "source": {"kind": "role_admin"}, "capped": p < RANK["manage"]}
        return answer("org_admin" if p >= RANK[need] else "capped", eff)
    e = effective(w, "shared", user, role, scope)
    granted = e["source"]["granted"] if e["source"] and e["source"]["kind"] == "grant" else None
    p = min(RANK[e["privilege"]], cap) if e["privilege"] else None
    eff = {"privilege": PRIV[p] if p else None, "source": e["source"],
           "capped": e["capped"] or (p is not None and p < RANK[e["privilege"]])}
    if p is not None and p >= RANK[need]:
        reason = "grant"
    elif granted is not None and RANK[granted] >= RANK[need]:
        reason = "capped"
    elif p == RANK["browse"]:
        reason = "browse_only"
    elif p is not None:
        reason = "insufficient"
    else:
        reason = "no_grant"
    return answer(reason, eff)


def r1_tree(w: World, mode: str, user: str, role: str) -> list:
    """access.rs tree: browsable nodes plus the ancestors leading to them (privilege None), by kind, name, id."""
    keep: dict = {}
    for nid in w.nodes:
        p = effective(w, mode, user, role, nid)["privilege"]
        if p is not None:
            keep[nid] = p
            for anc in _lineage(w, nid)[1:]:
                keep.setdefault(anc, None)
    out = [{**w.nodes[i], "privilege": p} for i, p in keep.items()]
    return sorted(out, key=lambda n: (KIND_ORDER[n["kind"]], n["name"], n["id"]))


class ExplorerApi(WsApi):
    """WsApi plus the explorer's routes (catalog_api.py) and slice 2's tool routes over a World, as `tester` (org
    admin) or `alice` (a ws_fin member, role viewer)."""

    def __init__(self, world: World | None = None, **kw):
        super().__init__(**kw)
        self.w = world or small_world()
        self.user, self.role = "tester", "admin"
        self.seen: list = []  # (method, path, X-CC-Workspace) of every /api call
        self.unmocked: list = []  # paths no mock answered (the shell mock's 503 "No database")
        self.done: list = []  # (method, path, body) of the writes answered here
        self.n = 0

    def _json(self, route, body, status=200):
        if status == 503 and body == {"error": "No database"}:
            self.unmocked.append(urlparse(route.request.url).path)
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    def as_member(self):
        self.user, self.role = "alice", "viewer"
        return self

    # ---- the request's view (catalog_api.read + _WorkspaceView) ----

    def _ws(self, request):
        return None if self.mode == "local" else (request.headers.get("x-cc-workspace") or "ws_default")

    def _tree(self, ws) -> list:
        nodes = r1_tree(self.w, self.mode, self.user, self.role)
        if ws is None:
            return nodes
        dec = lambda s, need: ws_decide(self.w, self.user, self.role, ws, s, need)
        vis = {n["id"] for n in nodes if n["kind"] == "namespace" and n["parent"] in self.w.bindings.get(ws, {})
               and dec(n["id"], "browse")["allowed"]}
        parents = {n["parent"] for n in nodes if n["kind"] == "namespace" and n["id"] in vis}
        return [n for n in nodes if (n["id"] in vis if n["kind"] == "namespace" else
                                     (n["id"] in parents or dec(n["id"], "browse")["allowed"])
                                     if n["kind"] == "catalog" else True)]

    def _decide(self, ws, tree, scope, need) -> bool:
        if ws is None:
            return decide(self.w, self.mode, self.user, self.role, scope, need)["allowed"]
        return any(n["id"] == scope for n in tree) and ws_decide(self.w, self.user, self.role, ws, scope,
                                                                 need)["allowed"]

    def _effective(self, ws, tree, scope):
        if ws is None:
            return effective(self.w, self.mode, self.user, self.role, scope)
        if not any(n["id"] == scope for n in tree):
            return None
        return ws_decide(self.w, self.user, self.role, ws, scope, "browse")["effective"]

    def _access(self, ws, tree, scope, need="browse"):
        if ws is None:
            a = decide(self.w, self.mode, self.user, self.role, scope, need)
        elif not any(n["id"] == scope for n in tree):
            return None
        else:
            a = ws_decide(self.w, self.user, self.role, ws, scope, need)
        return {"allowed": a["allowed"], "reason": a["reason"]}

    def _readable(self, ws, tree) -> list:
        return [n["id"] for n in tree if n["kind"] == "namespace" and self._decide(ws, tree, n["id"], "read")]

    def _summary(self, ns_ids) -> dict:  # catalog_store.namespace_summary
        out = {}
        for ns in ns_ids:
            kinds: dict = {}
            for a in self.w.assets:
                if a["namespace_id"] == ns:
                    kinds[a["kind"]] = kinds.get(a["kind"], 0) + 1
            runs, usd, budget = self.w.runs.get(ns, (0, 0.0, None))
            out[ns] = {"assets": kinds, "runs": runs, "month_usd": usd, "budget_usd": budget}
        return out

    def _assets_in(self, ns) -> list:  # catalog_store.assets_in
        rows = sorted((a for a in self.w.assets if a["namespace_id"] == ns), key=lambda a: (a["kind"], a["name"]))
        return [{k: a[k] for k in ("id", "kind", "name", "description", "created_at", "created_by")} for a in rows]

    def _path(self, nodes, nid) -> list:
        path, cur = [], nodes[nid]
        while cur is not None:
            path.insert(0, {"id": cur["id"], "name": cur["name"], "kind": cur["kind"]})
            cur = nodes.get(cur["parent"]) if cur.get("parent") else None
        return path

    def _verdict(self, ws, asset) -> tuple:
        """(verdict, chain_failed) of tool_filter (a `tool`) or server_filter (an `mcp_server`) for this principal:
        each registration group (a `tool`: the `tool` registrations of its name; a server: its own registrations and,
        per name, the `tool` registrations named mcp__<server>__…) passes when some registration passes
        ws_decide(read); every group must pass; a failure reports the first failing registration in asset-id order."""
        def same(kind, name):
            return sorted((a for a in self.w.assets if a["kind"] == kind and a["name"] == name), key=lambda a: a["id"])
        groups = [same(asset["kind"], asset["name"])]
        if asset["kind"] == "mcp_server":
            prefix = f"mcp__{asset['name']}__"
            groups += [same("tool", n) for n in sorted({a["name"] for a in self.w.assets
                                                         if a["kind"] == "tool" and a["name"].startswith(prefix)})]
        failed = []
        for g in groups:
            decs = [(a["id"], ws_decide(self.w, self.user, self.role, ws, a["namespace_id"], "read")) for a in g]
            if not any(d["allowed"] for _, d in decs):
                failed.append(decs[0])
        if not failed:
            return "allowed", None
        _, d = min(failed, key=lambda f: f[0])
        return d["reason"], d["chain_failed"]

    # ---- routes ----

    def handle(self, route, request):
        path, method = urlparse(request.url).path, request.method
        ws = self._ws(request)
        self.seen.append((method, path, request.headers.get("x-cc-workspace")))
        body = json.loads(request.post_data) if request.post_data else None
        j = self._json
        if path == "/api/auth/me":
            return j(route, {"authenticated": True, "username": self.user, "role": self.role})
        if path == "/api/auth/permissions":  # the role's actions as the Rust core decides them
            from context_compiler.dashboard import permissions
            return j(route, {"role": self.role, "permissions": permissions.effective_permissions(
                {"sub": self.user, "role": self.role})})
        if path == "/api/sources":  # the header chip (server: sources_api); nothing wrong to report here
            return j(route, {"sources": [], "warnings": [], "chip": {"colour": "green", "label": "Sources OK",
                                                                      "text": "Every data source that is set up is reporting."}})
        if path == "/api/incidents/summary":  # the sidebar's Incidents badge (server: incidents_api); detector off, no badge
            return j(route, {"db": True, "detector_on": False, "has_history": False, "show_badge": False, "open": 0,
                             "acknowledged": 0, "resolved": 0, "unresolved": 0,
                             "by_severity": {"suspected": 0, "confirmed": 0, "critical": 0},
                             "expectations_in_force": 0, "expectations_review": 0})
        if path == "/api/catalog/context":
            org_wide = True if self.mode == "local" else decide(self.w, "shared", self.user, self.role, ORG,
                                                                "read")["allowed"]
            return j(route, {"mode": self.mode, "user": self.user, "role": self.role, "default_scope": ORG,
                             "scope_header": "X-CC-Scope", "org_wide": org_wide})
        if path == "/api/workspaces":
            mine = [w for w in self.w.bindings if self.role == "admin" or self.user in self.w.members.get(w, ())]
            return j(route, {"workspaces": [{"id": w, "name": WS_NAMES[w],
                                             "ws_role": "admin" if self.role == "admin" else "user"} for w in mine]})
        m = re.match(r"^/api/w/([^/]+)/(summary|tools|tool-access)$", path)
        if m and m.group(1) in self.w.bindings:
            wid, rest = m.groups()
            if rest == "summary":
                names = {n["id"]: n["name"] for n in self.w.nodes.values()}
                return j(route, {"id": wid, "name": WS_NAMES[wid], "description": "",
                                 "my_role": "admin" if self.role == "admin" else "user", "status": "active",
                                 "bindings": [{"catalog": c, "name": names[c], "access": a}
                                              for c, a in self.w.bindings[wid].items()],
                                 "runs_schema_id": "ns_payroll", "proxy_public_url": PROXY_URL,
                                 "token_default_days": 90, "token_max_days": 365})
            if rest == "tools":  # tool_access_api.ws_tools + verdicts
                rows = []
                for a in sorted((a for a in self.w.assets if a["kind"] in TOOL_KINDS), key=lambda a: (a["name"], a["id"])):
                    ns = self.w.nodes[a["namespace_id"]]
                    cat = self.w.nodes[ns["parent"]]
                    if cat["id"] not in self.w.bindings[wid]:
                        continue
                    verdict, failed = self._verdict(wid, a)
                    rows.append({"asset_id": a["id"], "kind": a["kind"], "name": a["name"], "catalog_id": cat["id"],
                                 "catalog_name": cat["name"], "namespace_id": ns["id"], "namespace_name": ns["name"],
                                 "verdict": verdict, "chain_failed": failed})
                return j(route, {"tools": rows, "policy": {"unregistered_tools": "allow"}, "policy_version": 7})
            return j(route, {"counts": COUNTS if wid == "ws_fin" else [], "rows": [],
                             "rows_scope": "all" if self.role == "admin" else "own"})
        if path == "/api/data-handled":  # server.get_data_handled (no traffic recorded; compare=true adds the trend)
            return j(route, {"days": 7, "requests": 0, "personal_data": {"requests": 0, "detections": 0, "redacted": 0,
                                                                         "blocked": 0, "passed": 0},
                             "secret": {"requests": 0, "detections": 0, "blocked": 0},
                             "stored": {"redacted": 0, "tokenized": 0, "restorable": 0}, "vault_tokens": 0,
                             "restored": 0, "vault_key": False,
                             "trend": {"personal_data": {"now": 0, "previous": 0}, "secret": {"now": 0, "previous": 0}}})
        if path == "/api/audit":  # server.get_audit_log: a bare list of rows, newest first
            return j(route, [])
        if path == "/api/account/tokens":  # workspace_api.account_tokens
            return j(route, {"tokens": []})
        if path == "/api/catalog/tree":
            return j(route, {"mode": self.mode, "nodes": self._tree(ws)})
        if path.startswith("/api/catalog/nodes/") and path.endswith("/grants"):
            return self._grants(route, ws, path[len("/api/catalog/nodes/"):-len("/grants")])
        if path.startswith("/api/catalog/nodes/"):
            return self._node(route, ws, path[len("/api/catalog/nodes/"):])
        if path.startswith("/api/catalog/assets/"):
            return self._asset(route, ws, path[len("/api/catalog/assets/"):])
        if path == "/api/catalog/search":
            return self._search(route, request, ws)
        if (method == "POST" and path in ("/api/admin/catalog/assets", "/api/account/tools",
                                          "/api/admin/catalog/catalogs")) or (
                method == "PUT" and path.startswith("/api/account/workspaces/") and "/bindings/" in path):
            self.done.append((method, path, body))
            return self._write(route, path, body)
        return super().handle(route, request)

    def _node(self, route, ws, node_id):  # catalog_api.catalog_node
        j = self._json
        if not NODE_ID.match(node_id):
            return j(route, {"error": "invalid node id"}, 400)
        tree = self._tree(ws)
        nodes = {n["id"]: n for n in tree}
        node = nodes.get(node_id)
        if node is None:
            return j(route, {"error": "no such node, or it is not visible to you"}, 404)
        readable = self._decide(ws, tree, node_id, "read")
        out = {"node": node, "path": self._path(nodes, node_id),
               "children": [n for n in tree if n.get("parent") == node_id], "readable": readable,
               "effective": self._effective(ws, tree, node_id), "summary": None, "assets": None,
               "can_manage": self._decide(ws, tree, node_id, "manage"), "access": self._access(ws, tree, node_id),
               "child_summaries": None}
        if readable and node["kind"] == "namespace":
            out["summary"] = self._summary([node_id])[node_id]
            out["assets"] = self._assets_in(node_id)
        elif node["kind"] != "namespace":
            below = [n["id"] for n in tree if n["kind"] == "namespace"
                     and node_id in (n.get("parent"), nodes.get(n.get("parent"), {}).get("parent"))
                     and self._decide(ws, tree, n["id"], "read")]
            sums = self._summary(below)
            if readable:
                out["summary"] = {"namespaces": len(below), "runs": sum(s["runs"] for s in sums.values()),
                                  "month_usd": round(sum(s["month_usd"] for s in sums.values()), 6)}
            out["child_summaries"] = {n: {"assets": sum(s["assets"].values()), "runs": s["runs"],
                                          "month_usd": s["month_usd"]} for n, s in sums.items()}
        return j(route, out)

    def _asset(self, route, ws, asset_id):  # catalog_api.catalog_asset
        j = self._json
        if not ASSET_ID.match(asset_id):
            return j(route, {"error": "invalid asset id"}, 400)
        tree = self._tree(ws)
        nodes = {n["id"]: n for n in tree}
        asset = next((dict(a) for a in self.w.assets if a["id"] == asset_id), None)
        if asset is None or asset["namespace_id"] not in nodes or not self._decide(ws, tree, asset["namespace_id"],
                                                                                  "read"):
            return j(route, {"error": "no such asset, or it is not visible to you"}, 404)
        ns = asset["namespace_id"]
        governs = asset["name"] if asset["kind"] == "tool" else (
            f"mcp__{asset['name']}__*" if asset["kind"] == "mcp_server" else None)
        out = {"asset": asset, "path": self._path(nodes, ns), "effective": self._effective(ws, tree, ns),
               "access": self._access(ws, tree, ns, "read"), "can_manage": self._decide(ws, tree, ns, "manage"),
               "governs": governs, "tool_access": None}
        if ws is not None and asset["kind"] in TOOL_KINDS:
            verdict, failed = self._verdict(ws, asset)
            out["tool_access"] = {"verdict": verdict, "chain_failed": failed}
        return j(route, out)

    def _search(self, route, request, ws):  # catalog_api.catalog_search + catalog_store.search_assets
        j = self._json
        qs = parse_qs(urlparse(request.url).query)
        q, kind = (qs.get("q") or [""])[0].strip(), (qs.get("kind") or [""])[0]
        limit = (qs.get("limit") or ["20"])[0]
        if not 2 <= len(q) <= 64:
            return j(route, {"error": "q must be 2-64 characters"}, 400)
        if kind and kind not in ASSET_KINDS:
            return j(route, {"error": "unknown asset kind"}, 400)
        if not re.fullmatch(r"[0-9]{1,2}", limit) or not 1 <= int(limit) <= 50:
            return j(route, {"error": "limit must be 1-50"}, 400)
        limit = int(limit)
        tree = self._tree(ws)
        byid = {n["id"]: n for n in tree}
        low = q.lower()
        hits = [{"id": n["id"], "name": n["name"], "kind": n["kind"], "parent": n.get("parent")}
                for n in tree if low in n["name"].lower()] if not kind else []
        readable = set(self._readable(ws, tree))
        rows = sorted((a for a in self.w.assets if a["namespace_id"] in readable
                       and (low in a["name"].lower() or low in a["description"].lower())
                       and (not kind or a["kind"] == kind)),
                      key=lambda a: (a["name"].lower() != low, a["name"], a["id"]))
        assets = []
        for a in rows[:limit]:
            ns = byid.get(a["namespace_id"], {})
            cat = byid.get(ns.get("parent"), {})
            assets.append({"id": a["id"], "kind": a["kind"], "name": a["name"], "namespace_id": a["namespace_id"],
                           "catalog_id": cat.get("id"), "path": f"{cat.get('name', '')} › {ns.get('name', '')}"})
        return j(route, {"nodes": hits[:limit], "assets": assets, "truncated": len(rows) > limit or len(hits) > limit})

    def _grants(self, route, ws, node_id):  # catalog_api.catalog_node_grants + catalog_store.grants_on
        j = self._json
        if not NODE_ID.match(node_id):
            return j(route, {"error": "invalid node id"}, 400)
        tree = self._tree(ws)
        nodes = {n["id"]: n for n in tree}
        if node_id not in nodes:
            return j(route, {"error": "no such node, or it is not visible to you"}, 404)
        if not self._decide(ws, tree, node_id, "manage"):
            return j(route, {"error": "manage privilege required"}, 403)
        chain = [p["id"] for p in reversed(self._path(nodes, node_id))]
        depth = {sid: -i for i, sid in enumerate(chain)}
        rows = sorted((g for g in self.w.grants if g["scope"] in chain),
                      key=lambda g: (depth.get(g["scope"], 0), g["principal"]))
        return j(route, {"grants": [{"principal": g["principal"],
                                     "principal_kind": self.w.kinds.get(g["principal"], "user"), "scope": g["scope"],
                                     "scope_name": nodes[g["scope"]]["name"], "scope_kind": nodes[g["scope"]]["kind"],
                                     "privilege": g["privilege"], "granted_by": g["granted_by"],
                                     "granted_at": g["granted_at"], "inherited": g["scope"] != node_id}
                                    for g in rows]})

    def _write(self, route, path, body):
        j = self._json
        self.n += 1
        if path == "/api/admin/catalog/catalogs":  # catalog_api.admin_create_catalog
            cid = f"cat_{self.n:016x}"
            self.w.nodes[cid] = _n(cid, "catalog", body["name"], ORG)
            return j(route, {"ok": True, "id": cid})
        if "/bindings/" in path:  # workspace_api.account_bind
            wid, cid = path.split("/")[4], path.split("/")[6]
            self.w.bindings[wid][cid] = body.get("access", "read_write")
            return j(route, {"ok": True})
        aid = f"asset_{self.n:016x}"
        self.w.assets.append(_a(aid, body["kind"], body["name"], body["namespace_id"], body.get("description") or ""))
        if path == "/api/account/tools":  # tool_access_api.account_register_tool (the write withdrew access)
            return j(route, {"ok": True, "asset_id": aid, "replicas": {"acked": 2, "pending": 0}})
        return j(route, {"ok": True, "id": aid})  # catalog_api.admin_add_asset (a prompt withdraws nothing)


def _tree_ids(page) -> list:
    return page.locator("[role=treeitem]").evaluate_all("els => els.map(e => e.dataset.testid.slice(5))")


def _focused(page) -> str:
    return page.evaluate("document.activeElement && document.activeElement.dataset.testid || ''")


def _tabs(page) -> list:
    return page.get_by_test_id("catalog-detail").locator("[role=tab]").all_inner_texts()


def _answered(page):
    """Wait until the open page shows the server's answer: its access line (the organization page: its header), or the
    not-found state."""
    expect(page.locator("[data-testid=my-access], [data-testid=explorer-org], [data-testid=explorer-not-found]")
           .first).to_be_visible()


# ---- local mode ----

def test_local_explorer_pages_render_with_breadcrumbs(browser):
    api = ExplorerApi(mode="local")
    page, errors = _open(browser, api, "/catalog")
    expect(page.get_by_test_id("explorer-org")).to_contain_text("Catalogs")
    for name in ("Finance", "Support", "HR"):
        expect(page.get_by_test_id("explorer-catalogs")).to_contain_text(name)
    expect(page.get_by_role("treeitem")).to_have_count(4)  # the organization and its 3 catalogs, collapsed

    page.goto(BASE + "/catalog/cat_fin")
    expect(page.get_by_test_id("explorer-schemas")).to_contain_text("Payroll")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("Finance")
    expect(page.get_by_test_id("my-access")).to_contain_text("local mode")

    page.goto(BASE + "/catalog/ns_payroll/assets")
    table = page.get_by_test_id("explorer-assets")
    expect(table).to_contain_text("payroll_agent")
    expect(table).to_contain_text("Agent")
    expect(table).not_to_contain_text("Tool access")  # a workspace column only
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("Payroll")
    expect(page.get_by_test_id("tree-asset_00000000000000b3")).to_be_visible()  # the open schema's assets

    page.goto(BASE + f"/catalog/{REFUND}")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("refund_payment")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("payments")
    expect(page.get_by_test_id("asset-overview")).to_contain_text("refund_payment")  # governs
    assert _tabs(page) == ["Overview", "Permissions", "Provenance"]  # no Usage outside a workspace
    assert page.get_by_test_id("tool-verdict").count() == 0
    assert [p for _, p, h in api.seen if h is not None] == [], "local requests never carry X-CC-Workspace"
    marks = page.evaluate("performance.getEntriesByType('mark').map(m => m.name)")
    assert "cc:explorer:tree-painted" in marks
    assert errors == []
    page.close()


# ---- shared mode: an org admin ----

def test_tree_expands_filters_and_answers_the_keyboard(browser):
    api = ExplorerApi()
    page, errors = _open(browser, api, "/w/ws_fin/explore")
    cats = page.get_by_test_id("explorer-catalogs")
    expect(cats).to_contain_text("Finance")
    expect(cats).to_contain_text("Support")
    expect(cats).not_to_contain_text("HR")  # not bound to ws_fin
    assert _tree_ids(page) == [ORG, "cat_fin", "cat_sup"]  # first paint: catalogs collapsed
    expect(page.get_by_test_id("tree-cat_sup")).to_contain_text("read only")
    expect(page.get_by_test_id("tree-cat_fin")).not_to_contain_text("read only")
    expect(page.get_by_test_id(f"tree-{ORG}")).not_to_contain_text("(path only)")
    expect(page.get_by_test_id("tree-cat_fin")).to_have_attribute("aria-expanded", "false")

    # A click opens the catalog and expands it.
    page.get_by_test_id("tree-cat_fin").click()
    expect(page).to_have_url(BASE + "/w/ws_fin/explore/cat_fin")
    expect(page.get_by_test_id("tree-cat_fin")).to_have_attribute("aria-expanded", "true")
    expect(page.get_by_test_id("tree-cat_fin")).to_have_attribute("aria-selected", "true")
    assert _tree_ids(page) == [ORG, "cat_fin", "ns_payroll", "ns_payments", "cat_sup"] or \
        _tree_ids(page) == [ORG, "cat_fin", "ns_payments", "ns_payroll", "cat_sup"]
    first_schema = _tree_ids(page)[2]

    # Keyboard: Right enters the expanded catalog, Right expands the schema (its assets load), Down moves, Enter opens.
    page.get_by_test_id("tree-cat_fin").focus()
    page.keyboard.press("ArrowRight")
    _until(page, lambda: _focused(page) == f"tree-{first_schema}", "the focus on the first schema")
    expect(page).to_have_url(BASE + "/w/ws_fin/explore/cat_fin")  # moving the focus opens nothing
    page.keyboard.press("ArrowRight")
    expect(page.get_by_test_id(f"tree-{first_schema}")).to_have_attribute("aria-expanded", "true")
    _until(page, lambda: len(_tree_ids(page)) == 7, "the schema's 2 assets under it")
    page.keyboard.press("ArrowDown")
    child = _tree_ids(page)[3]
    assert child.startswith("asset_") and _focused(page) == f"tree-{child}"
    expect(page.get_by_test_id(f"tree-{child}")).to_have_attribute("aria-level", "4")
    page.keyboard.press("Enter")
    expect(page).to_have_url(BASE + f"/w/ws_fin/explore/{child}")
    expect(page.get_by_test_id("explorer-asset")).to_be_visible()
    # Left goes to the parent schema, Left again collapses it; Home / End reach the ends.
    page.get_by_test_id(f"tree-{child}").focus()
    page.keyboard.press("ArrowLeft")
    _until(page, lambda: _focused(page) == f"tree-{first_schema}", "the focus back on the schema")
    page.keyboard.press("ArrowLeft")
    expect(page.get_by_test_id(f"tree-{first_schema}")).to_have_attribute("aria-expanded", "false")
    assert page.get_by_test_id(f"tree-{child}").count() == 0
    page.keyboard.press("End")
    _until(page, lambda: _focused(page) == "tree-cat_sup", "End on the last row")
    page.keyboard.press("Home")
    _until(page, lambda: _focused(page) == f"tree-{ORG}", "Home on the first row")

    # The filter keeps matches and their ancestors, expanded; clearing it restores the tree.
    page.get_by_test_id("tree-filter").fill("pay")
    _until(page, lambda: "cat_sup" not in _tree_ids(page), "the filter to drop Support")
    ids = _tree_ids(page)
    assert {ORG, "cat_fin", "ns_payroll", "ns_payments"} <= set(ids) and "ns_tier1" not in ids, ids
    expect(page.get_by_test_id("tree-ns_payroll")).to_have_attribute("aria-expanded", "true")
    page.get_by_test_id("tree-filter").fill("zzz")
    expect(page.get_by_role("treeitem")).to_have_count(0)
    expect(page.get_by_text("No loaded names match.")).to_be_visible()
    page.get_by_test_id("tree-filter").fill("")
    expect(page.get_by_test_id("tree-cat_sup")).to_be_visible()
    assert errors == []
    page.close()


def test_search_opens_an_asset_with_its_tool_access_usage_and_permissions(browser):
    api = ExplorerApi()
    page, errors = _open(browser, api, "/w/ws_fin/explore")
    page.get_by_test_id("tree-filter").fill("refund")
    page.keyboard.press("Enter")
    hit = page.get_by_test_id(f"search-hit-{REFUND}")
    expect(hit).to_contain_text("Finance › payments")
    hits = page.get_by_test_id("search-results").locator("a")
    expect(hits).to_have_count(1)
    assert [p for m, p, h in api.seen if p == "/api/catalog/search"] and \
        all(h == "ws_fin" for m, p, h in api.seen if p == "/api/catalog/search")
    hit.click()
    expect(page).to_have_url(BASE + f"/w/ws_fin/explore/{REFUND}")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("refund_payment")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("payments")
    expect(page.get_by_test_id("asset-kind")).to_have_text("Tool")
    expect(page.get_by_test_id("tool-verdict")).to_have_text("allowed")
    expect(page.get_by_test_id("asset-overview")).to_contain_text("Issues a refund through the payments API")
    expect(page.get_by_test_id(f"tree-{REFUND}")).to_have_attribute("aria-selected", "true")  # the path opened
    assert _tabs(page) == ["Overview", "Usage", "Permissions", "Provenance"]

    page.get_by_test_id("tab-usage").click()
    expect(page).to_have_url(BASE + f"/w/ws_fin/explore/{REFUND}/usage")
    usage = page.get_by_test_id("asset-usage")
    expect(usage.locator("tbody tr")).to_have_count(2)
    expect(usage).to_contain_text("withheld")
    expect(usage).to_contain_text("12")
    expect(usage).not_to_contain_text("mcp__stripe__create_charge")
    expect(usage).not_to_contain_text("lookup_invoice")

    page.get_by_test_id("tab-permissions").click()
    perms = page.get_by_test_id("explorer-permissions")
    expect(perms).to_contain_text("Access to an asset comes from its schema.")
    expect(perms).to_contain_text("alice")
    expect(perms).to_contain_text("Finance (inherited)")
    expect(perms).not_to_contain_text(GROUP)  # held on ns_payroll, not on this asset's schema
    assert ("GET", "/api/catalog/nodes/ns_payments/grants", "ws_fin") in api.seen

    # An MCP server's usage is its mcp__<name>__* keys.
    page.goto(BASE + f"/w/ws_fin/explore/{STRIPE}/usage")
    usage = page.get_by_test_id("asset-usage")
    expect(usage).to_contain_text("mcp__stripe__create_charge")
    expect(usage).not_to_contain_text("refund_payment")
    expect(page.get_by_test_id("asset-overview")).to_have_count(0)

    # A kind filter narrows the hits to that kind (and no node hits); a foreign asset is never found.
    page.goto(BASE + "/w/ws_fin/explore")
    page.get_by_test_id("search-kind").select_option("prompt")
    page.get_by_test_id("tree-filter").fill("pay")
    page.keyboard.press("Enter")
    expect(page.get_by_test_id(f"search-hit-{PAYSLIP}")).to_be_visible()
    expect(page.get_by_test_id("search-results").locator("a")).to_have_count(1)
    assert page.get_by_test_id(f"search-hit-{AGENT}").count() == 0
    page.get_by_test_id("search-kind").select_option("")
    page.get_by_test_id("tree-filter").fill("salary")
    page.keyboard.press("Enter")
    expect(page.get_by_test_id("search-results")).to_contain_text("No matches you can see.")
    assert page.get_by_test_id(f"search-hit-{SALARY}").count() == 0
    assert errors == []
    page.close()


def test_missing_foreign_and_unknown_tab_render_in_the_explorer(browser):
    page, errors = _open(browser, ExplorerApi(), f"/w/ws_fin/explore/{SALARY}")
    expect(page.get_by_test_id("explorer-not-found")).to_be_visible()  # an asset of an unbound catalog
    expect(page.get_by_test_id("catalog-tree")).to_be_visible()  # the tree stays
    page.goto(BASE + "/w/ws_fin/explore/asset_ffffffffffffffff")
    expect(page.get_by_test_id("explorer-not-found")).to_be_visible()
    page.goto(BASE + "/w/ws_fin/explore/ns_people")
    expect(page.get_by_test_id("explorer-not-found")).to_be_visible()
    page.goto(BASE + "/w/ws_fin/explore/ns_payroll/bogus")  # an unknown tab: the default tab, no redirect
    expect(page.get_by_test_id("explorer-assets")).to_contain_text("payslip_prompt")
    expect(page).to_have_url(BASE + "/w/ws_fin/explore/ns_payroll/bogus")
    assert page.get_by_test_id("explorer-not-found").count() == 0
    assert errors == []
    page.close()


#: Every tree row ever put in the DOM, with the page's path at that moment (to catch a row shown even briefly).
TREE_SEEN = """
window.__treeSeen = [];
new MutationObserver(() => {
  for (const el of document.querySelectorAll('[role=treeitem]')) window.__treeSeen.push([location.pathname, el.dataset.testid]);
}).observe(document, {childList: true, subtree: true});
"""


def test_the_tree_is_read_in_the_workspace_only(browser):
    """The shell's tree read waits for the workspace (it was sent before X-CC-Workspace was set, so the server answered
    it for ws_default, reset a remembered scope against that tree and showed its catalogs in the explorer); one read
    serves the shell and the explorer; a workspace switch never shows the previous workspace's rows."""
    api = ExplorerApi()
    page = browser.new_page()
    errors: list = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token');"
                         "localStorage.setItem('cc_scope', 'ns_payroll');" + TREE_SEEN)
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + "/w/ws_fin/explore")
    _answered(page)
    expect(page.get_by_test_id("tree-cat_fin")).to_be_visible()
    trees = [h for m, p, h in api.seen if p == "/api/catalog/tree"]
    assert trees == ["ws_fin"], f"one tree read, in the workspace: {trees}"
    # The remembered scope is in ws_fin's tree, so it survives the load (ws_default's tree lacks it).
    assert page.evaluate("localStorage.getItem('cc_scope')") == "ns_payroll"
    expect(page.get_by_test_id("scope-indicator")).to_have_text("Finance / Payroll")
    ws_default_only = {f"tree-{i}" for i in ("cat_hr", "ns_people")}
    seen = {t for _, t in page.evaluate("window.__treeSeen")}
    assert seen and not seen & ws_default_only, seen

    # Switch to ws_default: its explorer never shows a row of ws_fin's tree, and its tree read carries ws_default.
    page.evaluate("window.__treeSeen = []")
    page.get_by_test_id("workspace-switcher").click()
    page.get_by_test_id("switch-ws_default").click()
    expect(page).to_have_url(BASE + "/w/ws_default/explore")
    expect(page.get_by_test_id("tree-cat_hr")).to_be_visible()
    seen = {t for path, t in page.evaluate("window.__treeSeen") if path.startswith("/w/ws_default/")}
    assert "tree-cat_hr" in seen and not seen & {"tree-cat_fin", "tree-cat_sup", "tree-ns_payroll"}, seen
    after = [h for m, p, h in api.seen if p == "/api/catalog/tree"][1:]
    assert after and set(after) == {"ws_default"}, after
    assert errors == []
    page.close()


def test_tool_access_column_and_admin_actions(browser):
    api = ExplorerApi()
    page, errors = _open(browser, api, "/w/ws_fin/explore/ns_payments")
    table = page.get_by_test_id("explorer-assets")
    expect(table.locator("tr", has_text="refund_payment")).to_contain_text("allowed")
    expect(table.locator("tr", has_text="stripe")).to_contain_text("allowed")
    page.goto(BASE + "/w/ws_fin/explore/ns_payroll")
    payslip = page.get_by_test_id("explorer-assets").locator("tr", has_text="payslip_prompt")
    expect(payslip).to_contain_text("Prompt")  # the row is there before its negative check
    expect(payslip).not_to_contain_text("allowed")  # not a tool
    expect(payslip).not_to_contain_text("withheld")
    assert _tabs(page) == ["Assets", "Overview", "Permissions"]

    # Register a prompt: R1's asset route.
    page.get_by_role("button", name="Register asset").click()
    page.locator("#cd-name").fill("close_prompt")
    page.get_by_role("button", name="Register", exact=True).click()
    expect(page.get_by_test_id("action-status")).to_have_text("Registered")
    expect(page.get_by_test_id("explorer-assets")).to_contain_text("close_prompt")
    assert api.done[-1] == ("POST", "/api/admin/catalog/assets",
                            {"namespace_id": "ns_payroll", "kind": "prompt", "name": "close_prompt", "description": ""})

    # Register a tool: slice 2's route, acknowledged by every proxy.
    page.goto(BASE + "/w/ws_fin/explore/ns_payments")
    page.get_by_role("button", name="Register asset").click()
    page.locator("#cd-kind").select_option("tool")
    page.locator("#cd-name").fill("void_payment")
    page.get_by_role("button", name="Register", exact=True).click()
    expect(page.get_by_test_id("action-status")).to_have_text("Withheld on all proxies")
    expect(page.get_by_test_id("explorer-assets")).to_contain_text("void_payment")
    assert api.done[-1] == ("POST", "/api/account/tools",
                            {"namespace_id": "ns_payments", "kind": "tool", "name": "void_payment", "description": ""})
    assert [p for _, p, _ in api.done].count("/api/admin/catalog/assets") == 1, "the tool never took R1's route"

    # A read-only binding: the chip, no manage (Rust caps it), so no Create schema and no Permissions.
    page.goto(BASE + "/w/ws_fin/explore/cat_sup")
    expect(page.get_by_test_id("binding-read-only")).to_be_visible()
    expect(page.get_by_test_id("my-access")).to_contain_text("content")
    assert _tabs(page) == ["Schemas", "Overview"]
    assert page.get_by_role("button", name="Create schema").count() == 0
    page.goto(BASE + "/w/ws_fin/explore/cat_fin")
    expect(page.get_by_role("button", name="Create schema")).to_be_visible()

    # Create a catalog: it is bound to this workspace and appears in the tree.
    page.goto(BASE + "/w/ws_fin/explore")
    page.get_by_role("button", name="Create catalog").click()
    page.locator("#cd-name").fill("Treasury")
    page.get_by_role("button", name="Create", exact=True).click()
    expect(page.get_by_test_id("action-status")).to_have_text("Catalog created")
    created = api.done[-2]
    assert created[:2] == ("POST", "/api/admin/catalog/catalogs") and created[2]["name"] == "Treasury"
    cid = next(i for i, n in api.w.nodes.items() if n["name"] == "Treasury")
    assert api.done[-1] == ("PUT", f"/api/account/workspaces/ws_fin/bindings/{cid}", {"access": "read_write"})
    expect(page.get_by_test_id(f"tree-{cid}")).to_contain_text("Treasury")
    expect(page.get_by_test_id("explorer-catalogs")).to_contain_text("Treasury")
    assert errors == []
    page.close()


# ---- shared mode: a member ----

def test_a_member_sees_browse_only_nodes_without_tabs_and_no_permissions(browser):
    api = ExplorerApi().as_member()
    page, errors = _open(browser, api, "/w/ws_fin/explore")
    expect(page.get_by_test_id(f"tree-{ORG}")).to_contain_text("(path only)")
    expect(page.get_by_test_id("explorer-catalogs")).to_contain_text("Support")
    assert page.get_by_role("button", name="Create catalog").count() == 0

    for nid in ("cat_sup", "ns_tier1"):
        page.goto(BASE + f"/w/ws_fin/explore/{nid}")
        expect(page.get_by_test_id("browse-only")).to_be_visible()
        expect(page.get_by_test_id("catalog-detail").locator("[role=tab]")).to_have_count(0)
        expect(page.get_by_test_id("my-access")).to_contain_text("browse")
    page.goto(BASE + "/w/ws_fin/explore/cat_fin")
    expect(page.get_by_test_id("explorer-schemas")).to_contain_text("Payroll")
    assert page.get_by_test_id("browse-only").count() == 0
    assert _tabs(page) == ["Schemas", "Overview"]
    page.goto(BASE + "/w/ws_fin/explore/ns_payroll/permissions")  # not offered: the default tab
    expect(page.get_by_test_id("explorer-assets")).to_be_visible()
    assert page.get_by_role("button", name="Register asset").count() == 0
    page.goto(BASE + f"/w/ws_fin/explore/{REFUND}")
    expect(page.get_by_test_id("tool-verdict")).to_have_text("allowed")
    assert _tabs(page) == ["Overview", "Usage", "Provenance"]

    # Slice 2's verdicts as the member sees them: stripe is withheld (mcp__stripe__payout is registered in Tier 1,
    # which I may only browse, and a server needs every tool it could expose), refund_payment is allowed.
    page.goto(BASE + "/w/ws_fin/explore/ns_payments")
    table = page.get_by_test_id("explorer-assets")
    expect(table.locator("tr", has_text="stripe")).to_contain_text("withheld — browse only, read needed")
    expect(table.locator("tr", has_text="refund_payment")).to_contain_text("allowed")
    expect(table.locator("tr", has_text="refund_payment")).not_to_contain_text("withheld")
    page.goto(BASE + f"/w/ws_fin/explore/{STRIPE}")
    expect(page.get_by_test_id("tool-verdict")).to_have_text("withheld — browse only, read needed")
    assert page.get_by_test_id("asset-overview").count() == 1
    page.goto(BASE + f"/w/ws_fin/explore/{MACRO}")  # in a schema I may only browse: the same answer as missing
    expect(page.get_by_test_id("explorer-not-found")).to_be_visible()

    # Search: the browsable node is found, the asset in it is not.
    page.get_by_test_id("tree-filter").fill("tier")
    page.keyboard.press("Enter")
    expect(page.get_by_test_id("search-hit-ns_tier1")).to_be_visible()
    assert page.get_by_test_id(f"search-hit-{MACRO}").count() == 0
    assert [p for _, p, _ in api.seen if p.endswith("/grants")] == [], "no Permissions read without can_manage"
    assert errors == []
    page.close()


# ---- three clicks or one search ----

def test_every_asset_within_three_clicks_or_one_search(browser):
    api = ExplorerApi()
    readable = set(api._readable("ws_fin", api._tree("ws_fin")))
    visible = [a for a in api.w.assets if a["namespace_id"] in readable]
    assert len(visible) == len(api.w.assets) - 1, "every asset but the unbound HR one"
    page, errors = _open(browser, api, "/w/ws_fin/explore")
    for a in visible:
        ns = api.w.nodes[a["namespace_id"]]
        page.goto(BASE + "/w/ws_fin/explore")
        expect(page.get_by_test_id("explorer-catalogs")).to_be_visible()
        for nid in (ns["parent"], ns["id"], a["id"]):  # three clicks: catalog, schema, asset
            page.get_by_test_id(f"tree-{nid}").click()
            expect(page).to_have_url(BASE + f"/w/ws_fin/explore/{nid}")
        expect(page.get_by_test_id("explorer-asset")).to_contain_text(a["name"])

        page.goto(BASE + "/w/ws_fin/explore")
        page.get_by_test_id("tree-filter").fill(a["name"])
        page.keyboard.press("Enter")  # one search
        hit = page.get_by_test_id(f"search-hit-{a['id']}")
        expect(hit).to_be_visible()
        hit.click()
        expect(page).to_have_url(BASE + f"/w/ws_fin/explore/{a['id']}")
        expect(page.get_by_test_id("explorer-asset")).to_contain_text(a["name"])
    assert errors == []
    page.close()


# ---- every existing URL still renders ----

LOCAL_EXPLORER = ["/catalog", "/catalog/cat_fin", "/catalog/ns_payroll", "/catalog/ns_payroll/assets",
                  "/catalog/ns_payroll/overview", "/catalog/cat_fin/permissions", f"/catalog/{REFUND}",
                  "/admin", "/admin/users", "/admin/namespaces", "/admin/grants", "/admin/budgets", "/admin/audit"]


@pytest.mark.parametrize("path", EXISTING + LOCAL_EXPLORER)
def test_every_existing_url_renders(browser, path):
    """Local mode: every route of slice 1's list, the explorer's and R1's admin pages, at their own URL."""
    api = ExplorerApi(mode="local")
    page, errors = _open(browser, api, path)
    page.wait_for_load_state("networkidle")
    assert urlparse(page.url).path == R1_REDIRECTS.get(path, path)
    assert page.get_by_text("Something went wrong").count() == 0, path
    if path.startswith("/catalog"):
        _answered(page)
        assert page.get_by_test_id("explorer-not-found").count() == 0, path
        assert api.unmocked == [], (path, api.unmocked)
    elif path.startswith("/admin"):
        expect(page.get_by_test_id("admin-home" if path == "/admin" else f"admin-{path.rsplit('/', 1)[1]}")).to_be_visible()
    assert page.get_by_test_id("workspace-switcher").count() == 0
    assert errors == [], (path, errors)
    page.close()


REDIRECTS = [("local", "/w/ws_default/explore/ns_payroll/assets", "/catalog/ns_payroll/assets"),
             ("local", "/w/ws_default/explore", "/catalog"),
             ("shared", "/catalog/ns_payroll/assets", "/w/ws_fin/explore/ns_payroll/assets"),
             ("shared", "/catalog", "/w/ws_fin/explore"),
             ("shared", f"/catalog/{REFUND}/usage", f"/w/ws_fin/explore/{REFUND}/usage"),
             ("shared", "/w/ws_fin/catalog/ns_payroll/overview", "/w/ws_fin/explore/ns_payroll/overview")]


@pytest.mark.parametrize("mode,path,lands", REDIRECTS)
def test_explorer_redirects_keep_the_tab(browser, mode, path, lands):
    api = ExplorerApi(mode=mode)
    page, errors = _open(browser, api, path)
    expect(page).to_have_url(BASE + lands)
    _answered(page)
    assert page.get_by_test_id("explorer-not-found").count() == 0
    assert api.unmocked == [], api.unmocked
    assert errors == [], errors
    page.close()


@pytest.mark.parametrize("path", ["/admin", "/admin/users", "/admin/namespaces", "/admin/grants", "/admin/budgets",
                                  "/admin/audit"])
def test_r1_admin_pages_render_in_shared_mode(browser, path):
    page, errors = _open(browser, ExplorerApi(), path)
    expect(page).to_have_url(BASE + path)
    expect(page.get_by_test_id("admin-home" if path == "/admin" else f"admin-{path.rsplit('/', 1)[1]}")).to_be_visible()
    assert errors == []
    page.close()


# ---- client perf (spec 10), a 1,051-node tree ----

#: The time of the last input event (the performance.now() clock), for the filter measure.
PERF_HOOK = "document.addEventListener('input', e => { window.__lastInput = e.timeStamp }, true);"
#: The network end of every tree answer (Resource Timing): the shell and the explorer share one read per workspace
#: (test_the_tree_is_read_in_the_workspace_only); the latest answer before the mark is taken.
TREE_ANSWERS = ("performance.getEntriesByType('resource').filter(e => new URL(e.name).pathname === '/api/catalog/tree')"
                ".map(e => e.responseEnd)")


def big_world() -> World:
    nodes = [_n(ORG, "org", "Organization", None)]
    for c in range(50):
        nodes.append(_n(f"cat_c{c:02d}", "catalog", f"Catalog {c:02d}", ORG))
        nodes += [_n(f"ns_c{c:02d}_s{s:02d}", "namespace", f"c{c:02d}_s{s:02d}", f"cat_c{c:02d}") for s in range(20)]
    assert len(nodes) == 1051
    return World(nodes, [], {"ws_fin": {f"cat_c{c:02d}": "read_write" for c in range(50)}, "ws_default": {}},
                 [], {"ws_fin": set(), "ws_default": set()})


def _mark(page, name):
    page.wait_for_function(f"performance.getEntriesByName('{name}').length > 0")
    return page.evaluate(f"performance.getEntriesByName('{name}').at(-1).startTime")


@pytest.mark.perf
def test_explorer_client_perf(browser):
    gates = os.environ.get("CC_PERF_GATES") == "1"
    paint, filt, rows = [], [], []
    for _ in range(3):
        page = browser.new_page()
        page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token');" + PERF_HOOK)
        api = ExplorerApi(world=big_world())
        page.route("**/*", lambda route, request, api=api: _serve(route, request, api))
        page.goto(BASE + "/w/ws_fin/explore")
        painted = _mark(page, "cc:explorer:tree-painted")
        answered = max(t for t in page.evaluate(TREE_ANSWERS) if t <= painted)
        paint.append(painted - answered)
        rows.append(page.locator("[role=treeitem]").count())
        page.get_by_test_id("tree-filter").fill("c07_s1")
        filtered = _mark(page, "cc:explorer:filtered")
        filt.append(filtered - page.evaluate("window.__lastInput"))
        _until(page, lambda page=page: page.locator("[role=treeitem]").count() == 12, "org, Catalog 07 and its 10 matches")
        page.close()
    med = (statistics.median(paint), statistics.median(filt), statistics.median(rows))
    print(f"\nexplorer client perf (median of 3, 1,051 nodes): first paint {med[0]:.1f} ms (target <= 200), "
          f"filter {med[1]:.1f} ms (target <= 100), first-paint rows {med[2]} (target <= 60); "
          f"runs paint={[round(x, 1) for x in paint]} filter={[round(x, 1) for x in filt]} rows={rows}")
    if gates:
        assert med[0] <= 200 and med[1] <= 100 and med[2] <= 50 + 10, med
