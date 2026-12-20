"""Every workspace-scoped and account route of the dashboard (`scope.ROUTE_SCOPES`, read at run time), called as members
of A, B and C, as the default organization's admin and as someone in no workspace, against each workspace's ids: 0
foreign markers in any answer.

A marker is any string that identifies another workspace's (or organization's) data: ids and marker names of its runs,
tokens, project, catalog, schema, assets, connector, MCP server, gateway, host, guard messages. A principal's own
workspace is not foreign to it; the default organization's admin sees A and B in the organization's views (account
views, the component graph with its workspace and token ids) but only the acting workspace's runs in a workspace-scoped
read (`run_level`), and never anything of C (the second organization); someone in no workspace sees nothing; unattributed rows (`ZZ_NOBODY_MARK`) show only
to the admin. Identity rows (users, groups, service principals) are install-wide by design (TENANCY `directory`) and are
not markers. A request's own path and header are not counted when an error echoes them. Mutating routes are called only
by principals the route must refuse, and the tenant tables must be byte-identical afterwards.

The routes of the embedded runtime (`/api/runtime/*`, workspace class, authenticated by runtime credentials, not by a
dashboard principal) are checked by test_isolation_suite_embedded_pg.py; the result here is 0 only when that file names
the route."""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import seed
from .report import Results, missing

AREA = "routes"
COVERED_CLASSES = ("workspace", "runs_list", "run", "ws_member", "ws_manage", "account")
EMBEDDED_FILE = Path(__file__).resolve().parents[1] / "test_isolation_suite_embedded_pg.py"
NOBODY = "ZZ_NOBODY_MARK"
#: Tenant tables a refused request may legitimately touch (counters of the refusal itself).
NOISE = frozenset({"cc_auth_events"})
#: table -> owner column. A deployment under traffic (the scaling test) keeps writing these tables for the workspaces
#: it serves, with no request of the suite: their digest then covers only the rows owned by this world's own
#: workspaces, so a route that changes another workspace's row (or any row of this world) still fails, while the
#: running deployment's churn on other workspaces' rows is not mistaken for it. Empty by default (the single-process
#: suite digests every row of every tenant table).
SCOPED_TO_WORLD: dict = {}
_PARAM = re.compile(r"{(\w+)(?::\w+)?}")


def covered_routes() -> list:
    """(method, path) of every route whose class is a workspace or an account one, from the product's own table."""
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    return sorted(k for k, cls in ROUTE_SCOPES.items() if cls in COVERED_CLASSES)


def is_runtime(path: str) -> bool:
    return path.startswith("/api/runtime/")


def ids_of(tag) -> dict:
    """The value of every path parameter that names something of this workspace."""
    return {"workspace_id": tag.workspace, "run_id": tag.runs[0] if tag.runs else "", "component": "guard",
            "principal_id": f"{tag.tag}_user", "project_id": tag.project, "token_id": tag.token_ids.get(f"{tag.tag}_user", ""),
            "group_id": tag.group, "catalog_id": tag.catalog, "node_id": tag.namespace, "asset_id": tag.asset,
            "connector_id": tag.connector, "server_id": tag.server, "gateway_id": tag.gateway, "agent_id": tag.agent, "client_id": tag.client,
            "username": tag.breakglass, "name": f"dataset-{tag.tag}", "model": tag.model,
            "key": tag.finding,
            # the objects of `seed._objects`: one real row of each in every workspace (or its organization)
            "role_id": tag.role, "assignment_id": tag.assignment, "mapping_id": tag.mapping,
            "dashboard_id": tag.dashboard, "application_id": tag.application, "client_profile": tag.client_profile,
            "department_id": tag.department, "user_id": f"{tag.tag}_user", "workflow_id": tag.workflow,
            "version_id": tag.version, "experiment_id": tag.experiment, "kind": "replay_profile",
            "object_id": tag.profile_object, "action": "approve", "span_id": tag.span, "request_id": tag.reident,
            "judge_id": tag.judge, "rule_id": tag.judge_rule, "collection_id": tag.collection,
            "execution_id": tag.execution, "version": "1", "set_id": tag.test_set, "connection_id": tag.connection,
            "role": "judge", "import_id": tag.import_id, "application": tag.application, "agent": tag.proposed_agent}


def markers(tag) -> list:
    """What identifies this workspace's data in an answer (not its identity rows: those are install-wide)."""
    m = tag.marker
    out = [tag.workspace, f"{m} workspace", f"{m} description", f"{m}_catalog", f"{m}_schema", f"{m}_prompt",
           f"{m}_tool", f"{m}_mcp", f"{m}_connector", f"{m} project", f"{m}_gateway", f"{m}_agent", f"{m} run warn",
           f"{m} subagent warn", tag.catalog, tag.namespace, tag.asset, tag.tool, tag.project, tag.connector,
           tag.server, tag.gateway, tag.agent, tag.host, tag.child, tag.model, *tag.extra_markers, *tag.runs,
           *tag.token_ids.values()]
    return sorted({x for x in out if x and len(x) >= 4})


def run_level(tag) -> list:
    """The run-level part of a workspace's markers: what a workspace-scoped read of another workspace must not show
    even to the organization's admin (its org-wide views do show workspace and token ids and the component graph)."""
    return sorted({x for x in (tag.child, *tag.runs, f"{tag.marker} run warn", f"{tag.marker} subagent warn",
                               *workspace_level(tag)) if x})


def workspace_level(tag) -> list:
    """The ids and names of the objects a workspace owns (dashboards, applications, workflows, spans, ...): shown in
    that workspace only, even to the organization's admin (organization-level rows, the roles and departments, are
    visible to it)."""
    org_level = {tag.role, tag.assignment, tag.department, f"{tag.marker}_role", f"{tag.marker} department"}
    return [x for x in tag.extra_markers if x not in org_level]


def _delegated(method: str, path: str) -> bool:
    """Whether the route is one a workspace admin reaches through delegated access (`delegated_access.ROUTES`) on a
    resource of its own workspace (a workspace or one of its applications; departments and the audit are not)."""
    from context_compiler import delegated_access as d
    hit = d.ROUTES.get((method, path))
    return bool(hit) and hit[1] in (d.WORKSPACE, d.APPLICATION) and hit[0] != "delegated.department.policy"  # department admins only


def _visible_tags(who: str, target: str, cls: str, delegated: bool = False) -> set:
    """The tags whose data `who` may see when acting in `target` (a workspace route) or on the account (no target).
    On an account route that delegated access opens (`delegated.workspace.view` and the like), the admin of a workspace
    is admitted to that workspace's own resource: it sees its own workspace there, never another one."""
    home = who[0] if who[:1] in seed.TAGS and who[1:2] == "_" else None
    if cls == "account":
        if delegated and who.endswith("_admin") and home in seed.TAGS:
            return {home}
        return {"a", "b"} if who == "root" else set()  # the admin's account views: its organization
    if who == "root":
        return {target} if target in ("a", "b") else set()
    return {target} if home == target else set()


def _send(world, who, method, path, ws, body):
    try:
        return world.api.call(who, method, path, ws, body)
    except Exception as e:  # noqa: BLE001 - a transport failure is a failed check, not a skipped one
        return seed.Reply(599, str(e).encode())


def _scan(text: str, names: list, request: str) -> list:
    return [n for n in names if n in text and n not in request]


def _digest(world) -> dict:
    """md5 of every tenant table's rows, one statement."""
    from context_compiler import rls
    with world.connect(autocommit=True) as c:
        tables = [t for t in rls.tenant_tables() if t not in NOISE
                  and c.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is not None]
        owned = ", ".join("'" + t.workspace.replace("'", "''") + "'" for t in world.tags.values() if t.workspace)

        def one(t):
            where = f" WHERE x.{SCOPED_TO_WORLD[t]} IN ({owned})" if t in SCOPED_TO_WORLD and owned else ""
            return f"SELECT '{t}', coalesce(md5(string_agg(x::text, ',' ORDER BY x::text)), '') FROM {t} x{where}"
        sql = " UNION ALL ".join(one(t) for t in tables)
        return dict(c.execute(sql).fetchall())


def probe_route(world, method: str, path: str, cls: str) -> tuple:
    """(foreign count, detail) of one route over the whole principal x workspace matrix."""
    from context_compiler.dashboard.scope import ROUTE_SCOPES  # noqa: F401 - the class decides the matrix
    params = _PARAM.findall(path)
    unknown = sorted(set(params) - set(ids_of(world.tags["a"])))
    if unknown:
        return 1, f"no id source for {{{', '.join(unknown)}}}: add it to ids_of"
    header_class = cls in ("workspace", "runs_list", "run")
    uses_target = bool(params) or header_class
    mutating = method != "GET"
    principals = ["a_user", "b_user", "c_user", "outsider"] if mutating else ["a_user", "a_admin", "b_user", "c_user",
                                                                              "root", "outsider"]
    if mutating and cls in ("ws_member", "ws_manage"):
        principals = ["a_user", "a_admin", "b_user", "c_user", "outsider"]
    foreign, detail, calls = 0, [], 0
    before = _digest(world) if mutating else None
    for who in principals:
        for target in (seed.TAGS if uses_target else ("a",)):
            home = who[0] if who[:1] in seed.TAGS and who[1:2] == "_" else None
            if mutating and home == target:
                continue  # the principal's own workspace: a mutation there is legitimate, not a probe
            tag = world.tags[target]
            url = path
            for p in params:
                url = url.replace("{" + p + "}", ids_of(tag)[p]).replace("{" + p + ":path}", ids_of(tag)[p])
            ws = tag.workspace if header_class else None
            body = {} if mutating else None
            r = _send(world, who, method, url, ws, body)
            calls += 1
            visible = _visible_tags(who, target, cls, _delegated(method, path))
            names = [n for t in seed.TAGS if t not in visible
                     for n in (run_level(world.tags[t]) if who == "root" and world.tags[t].org == "org_default"
                               else markers(world.tags[t]))]
            if who != "root":
                names.append(NOBODY)
            found = _scan(r.text, names, url + (ws or ""))
            bad = bool(found) or r.status_code >= 500
            if mutating and cls == "account" and r.status_code < 400:
                bad, found = True, found + [f"{r.status_code} for a non-admin"]
            if bad:
                foreign += max(1, len(found))
                detail.append(f"{who}->{target} {r.status_code}: {sorted(found)[:3]}")
                if os.environ.get("CC_ISO_DEBUG"):  # the first answer that carried a foreign marker, for a failing route
                    detail.append("answer: " + r.text[:1500])
    if mutating:
        after = _digest(world)
        changed = sorted(t for t in before if before[t] != after.get(t))
        if changed:
            foreign += len(changed)
            detail.append(f"changed {changed[:3]}")
    return foreign, f"{calls} calls" + ("; " + "; ".join(detail[:4]) if detail else "")


def run(world, results: Results) -> Results:
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    embedded = EMBEDDED_FILE.read_text(encoding="utf-8")
    for method, path in covered_routes():
        key = f"{method} {path}"
        if is_runtime(path):
            named = path in embedded
            results.add(AREA, key, 0 if named else 1,
                        "embedded suite" if named else "no check in test_isolation_suite_embedded_pg.py names it")
            continue
        n, detail = probe_route(world, method, path, ROUTE_SCOPES[(method, path)])
        results.add(AREA, key, n, detail)
    return results


def expected() -> list:
    return [f"{m} {p}" for m, p in covered_routes()]


def coverage(results: Results) -> list:
    return missing(expected(), results.of(AREA))
