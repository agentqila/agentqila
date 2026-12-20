"""The application use list: which tools, MCP servers and skills an application's agents may use (observe-first).

Not ownership. The list is read from what already expresses "application X may use resource Y": an explicit
asset-level grant in cc_catalog_grants to the application's service principal, on an asset whose catalog is bound to
the application's workspace. Namespace- or catalog-wide grants are not use-list entries (they are not explicit for one
resource). Nothing is copied into the application. What this module adds is per-application state on cc_applications
(`use_list_mode`, the agents' narrowing, a version) and a content-free per-minute counter of what each application
called (cc_application_use_minutes) for the "seen in use" and "would have been denied" views.

Rust (cc_catalog::use_list, through the `application_config` op) validates and decides; this module reads facts,
persists and transports. No fallback decision is made here.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from context_compiler import embedded_core, workspace_store
from context_compiler.workspace_api import _Conflict

KINDS = ("tool", "mcp_server", "skill")
#: The privileges that let a principal use an asset (browse only lists it).
USE_PRIVILEGES = ("read", "content", "manage")
VERDICTS = ("allow", "deny", "would_deny")
#: Skill deliveries are counted in cc_application_use_minutes under `skill:<name>` (never confused with a tool).
SKILL_PREFIX = "skill:"
MAX_DAYS = 90

SCHEMA = """
ALTER TABLE cc_applications ADD COLUMN IF NOT EXISTS use_list_mode VARCHAR(16) NOT NULL DEFAULT 'observe';
ALTER TABLE cc_applications ADD COLUMN IF NOT EXISTS use_list_agents JSONB NOT NULL DEFAULT '{}';
ALTER TABLE cc_applications ADD COLUMN IF NOT EXISTS use_list_version BIGINT NOT NULL DEFAULT 1;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_applications_use_list_mode_check') THEN
    ALTER TABLE cc_applications ADD CONSTRAINT cc_applications_use_list_mode_check
      CHECK (use_list_mode IN ('observe', 'enforce'));
  END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS cc_applications_id_workspace ON cc_applications(application_id, workspace_id);
CREATE TABLE IF NOT EXISTS cc_application_use_minutes (
 minute TIMESTAMPTZ NOT NULL,
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 application_id VARCHAR(48) NOT NULL,
 tool VARCHAR(128) NOT NULL,
 verdict VARCHAR(16) NOT NULL CHECK (verdict IN ('allow', 'deny', 'would_deny')),
 reason VARCHAR(32) NOT NULL DEFAULT '',
 count INT NOT NULL DEFAULT 0,
 PRIMARY KEY (minute, application_id, tool, verdict, reason),
 FOREIGN KEY (application_id, workspace_id) REFERENCES cc_applications(application_id, workspace_id)
);
ALTER TABLE cc_applications ADD COLUMN IF NOT EXISTS embedded_sdk_check VARCHAR(48);
CREATE INDEX IF NOT EXISTS cc_application_use_minutes_app ON cc_application_use_minutes(application_id, minute DESC);
"""


def invalid(code: str):
    raise workspace_store.WorkspaceWriteError(code)


def core(action: str, value: dict) -> dict:
    """One use-list action in Rust; a refusal is a WorkspaceWriteError with Rust's fixed code."""
    out = embedded_core.handle('application_config', action=action, input=value)
    if out.get('ok') is not True:
        code = str(out.get('error') or 'use_list_core_unavailable')
        if code.startswith(('invalid_', 'agent_', 'use_list_')):
            invalid(code)
        raise RuntimeError('use_list_core_unavailable')
    return {k: v for k, v in out.items() if k != 'ok'}


def options() -> dict:
    return core('use_list_options', {})


def _org(conn, workspace: str) -> Optional[str]:
    row = conn.execute('SELECT org_id FROM cc_workspaces WHERE workspace_id=%s', (workspace,)).fetchone()
    return row[0] if row else None


def _app(conn, workspace: str, application: str, lock: bool = False) -> Optional[dict]:
    row = conn.execute('SELECT application_id, workspace_id, principal_id, status, agents, use_list_mode, use_list_agents, '
                       'use_list_version FROM cc_applications WHERE workspace_id=%s AND application_id=%s'
                       + (' FOR UPDATE' if lock else ''), (workspace, application)).fetchone()
    if row is None:
        return None
    keys = ('application_id', 'workspace_id', 'principal_id', 'status', 'agents', 'mode', 'narrowing', 'version')
    return dict(zip(keys, row))


def granted(conn, workspace: str, principal: str) -> list:
    """The principal's explicit asset grants of a use-list kind, with whether the asset's catalog is bound here."""
    rows = conn.execute(
        """SELECT a.asset_id, a.kind, a.name, c.org_id, g.privilege, (b.workspace_id IS NOT NULL), g.granted_by
           FROM cc_catalog_grants g JOIN cc_assets a ON a.asset_id = g.scope_id
           JOIN cc_namespaces n ON n.namespace_id = a.namespace_id JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
           LEFT JOIN cc_workspace_bindings b ON b.catalog_id = c.catalog_id AND b.workspace_id = %s
           WHERE g.principal = %s AND a.kind = ANY(%s) ORDER BY a.kind, a.name, a.asset_id LIMIT 2000""",
        (workspace, principal, list(KINDS))).fetchall()
    return [{'asset_id': r[0], 'kind': r[1], 'name': r[2], 'org': r[3], 'privilege': r[4], 'bound': bool(r[5]),
             'granted_by': r[6]} for r in rows]


def available(conn, workspace: str) -> list:
    """Resources of a use-list kind in catalogs bound to the workspace: what an administrator may grant from here."""
    rows = conn.execute(
        """SELECT a.asset_id, a.kind, a.name, a.description, n.namespace_id, c.catalog_id
           FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
           JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
           JOIN cc_workspace_bindings b ON b.catalog_id = c.catalog_id AND b.workspace_id = %s
           WHERE a.kind = ANY(%s) ORDER BY a.kind, a.name LIMIT 2000""", (workspace, list(KINDS))).fetchall()
    return [{'asset_id': r[0], 'kind': r[1], 'name': r[2], 'description': r[3], 'namespace_id': r[4],
             'catalog_id': r[5]} for r in rows]


def _list(conn, app: dict, grants: list) -> dict:
    """The facts Rust decides on (the UseList shape). Only bound, usable grants are entries; a grant on a resource
    from another organization is passed with its own org, so Rust never counts it."""
    from context_compiler import capmesh_sync, catalog_store
    org = _org(conn, app['workspace_id'])
    caps = capmesh_sync.capability_facts(conn, org)  # CapMesh lifecycle facts (empty without CapMesh): Rust decides
    return {**({'capabilities': caps} if caps else {}),
            'application': app['application_id'], 'workspace': app['workspace_id'], 'org': org,
            'mode': app['mode'], 'version': int(app['version']), 'grants_version': catalog_store.hierarchy_version(conn),
            'grants': [{'kind': g['kind'], 'name': g['name'], 'asset_id': g['asset_id'], 'workspace': app['workspace_id'],
                        'org': g['org']} for g in grants if g['bound'] and g['privilege'] in USE_PRIVILEGES],
            'agents': dict(app['narrowing'] or {})}


def load_for_principal(conn, principal: Optional[str]) -> Optional[dict]:
    """The use list of the application whose service principal is `principal`, or None (not an application: the
    call has no application identity and nothing changes). A disabled application gets None: its credentials are
    revoked and the existing gate refuses it."""
    if not principal:
        return None
    row = conn.execute('SELECT application_id, workspace_id FROM cc_applications WHERE principal_id=%s AND status=%s',
                       (principal, 'active')).fetchone()
    if row is None:
        return None
    app = _app(conn, row[1], row[0])
    return _list(conn, app, granted(conn, app['workspace_id'], principal))


def _counts(conn, workspace: str, application: str, days: int) -> dict:
    rows = conn.execute(
        """SELECT tool, verdict, reason, SUM(count) FROM cc_application_use_minutes
           WHERE workspace_id=%s AND application_id=%s AND minute >= NOW() - make_interval(days => %s)
           GROUP BY tool, verdict, reason ORDER BY tool""", (workspace, application, days)).fetchall()
    return [{'tool': r[0], 'verdict': r[1], 'reason': r[2] or None, 'count': int(r[3])} for r in rows]


def _days(days: Any) -> int:
    try:
        return max(1, min(MAX_DAYS, int(days)))
    except (TypeError, ValueError):
        return 7


def _seen(counts: list, grant: dict) -> int:
    """Calls attributed to a grant: an exact tool, or `mcp__<server>__*` for a server."""
    def hit(tool):
        if grant['kind'] == 'mcp_server':
            return tool.startswith(f"mcp__{grant['name']}__")
        if grant['kind'] == 'skill':
            return tool == SKILL_PREFIX + grant['name']
        return tool == grant['name']
    return sum(c['count'] for c in counts if c['verdict'] == 'allow' and hit(c['tool']))


def view(conn, workspace: str, application: str, days: Any = 7) -> Optional[dict]:
    """The use list by kind: granted (with seen-in-use counts), available, mode, options, and the Rust resolution
    (effective set, deny-all flag, versions) per registered agent."""
    app = _app(conn, workspace, application)
    if app is None:
        return None
    days = _days(days)
    grants = granted(conn, workspace, app['principal_id'])
    facts = _list(conn, app, grants)
    resolved = core('use_list_resolve', {'list': facts})
    counts = _counts(conn, workspace, application, days)
    have = {g['asset_id'] for g in grants}
    by_kind: dict = {k: {'granted': [], 'available': []} for k in KINDS}
    from context_compiler import capmesh_sync
    avail = available(conn, workspace)
    prov = capmesh_sync.provenance(conn, [g['asset_id'] for g in grants] + [a['asset_id'] for a in avail])
    caps = facts.get('capabilities') or {}
    for g in grants:
        state = ('granted' if g['bound'] and g['privilege'] in USE_PRIVILEGES else
                 'not_bound' if not g['bound'] else 'browse_only')
        row = {**g, 'state': state, 'seen': _seen(counts, g)}
        if g['asset_id'] in prov:  # CapMesh provenance badge; `capability` is the fact Rust decides on
            row['capmesh'] = {**prov[g['asset_id']], 'stale': bool(caps.get(f"{g['kind']}:{g['name']}", {}).get('stale'))}
        by_kind[g['kind']]['granted'].append(row)
    for a in avail:
        if a['asset_id'] not in have:
            by_kind[a['kind']]['available'].append({**a, **({'capmesh': prov[a['asset_id']]} if a['asset_id'] in prov else {})})
    agents = {}
    for agent in sorted(app['agents'] or {}):
        r = core('use_list_resolve', {'list': facts, 'agent': agent})
        agents[agent] = {'narrowed': agent in facts['agents'], 'keep': facts['agents'].get(agent),
                         'effective': r['effective'], 'deny_all': r['deny_all']}
    preview = sum(c['count'] for c in counts if c['verdict'] == 'would_deny')
    check = conn.execute('SELECT embedded_sdk_check FROM cc_applications WHERE application_id=%s',
                         (application,)).fetchone()
    return {'application_id': application, 'workspace_id': workspace, 'mode': app['mode'], 'version': int(app['version']),
            'kinds': by_kind, 'agents': agents, 'effective': resolved['effective'], 'deny_all': resolved['deny_all'],
            'versions': resolved['versions'], 'days': days, 'options': options(),
            'enforce_preview': {'would_deny_calls': preview, 'days': days},
            'setup_checks': setup_checks(check[0] if check else None)}


#: The content-free setup checks of the embedded SDK path (code -> text), set when a bundle is requested.
SDK_CHECKS = {
    'sdk_too_old_for_use_list': 'An embedded SDK of this application is too old for the use list: in enforce its '
                                'bundle requests are refused (409); upgrade the SDK.',
    'sdk_too_old_to_report_would_deny': 'An embedded SDK of this application is too old to report would-deny: in '
                                        'observe its calls are not checked against the use list; upgrade the SDK.',
}


def setup_checks(code: Optional[str]) -> list:
    return [{'code': code, 'text': SDK_CHECKS[code]}] if code in SDK_CHECKS else []


def note_sdk(conn, principal: str, code: Optional[str]) -> None:
    """Record (or clear) the embedded-SDK setup check of the application whose principal fetched a bundle."""
    conn.execute('UPDATE cc_applications SET embedded_sdk_check=%s WHERE principal_id=%s '
                 'AND embedded_sdk_check IS DISTINCT FROM %s', (code, principal, code))


def observed(conn, workspace: str, application: str, days: Any = 7) -> Optional[dict]:
    """What the application called in the last `days` days against its list: unused grants and would-deny calls."""
    app = _app(conn, workspace, application)
    if app is None:
        return None
    days = _days(days)
    grants = [g for g in granted(conn, workspace, app['principal_id']) if g['bound'] and g['privilege'] in USE_PRIVILEGES]
    counts = _counts(conn, workspace, application, days)
    unused = [{'asset_id': g['asset_id'], 'kind': g['kind'], 'name': g['name']} for g in grants if not _seen(counts, g)]
    would = [c for c in counts if c['verdict'] == 'would_deny']
    denied = [c for c in counts if c['verdict'] == 'deny']
    used = [c for c in counts if c['verdict'] == 'allow']
    return {'application_id': application, 'days': days, 'mode': app['mode'], 'used': used, 'unused_grants': unused,
            'would_deny': would, 'denied': denied, 'would_deny_calls': sum(c['count'] for c in would)}


def _bump(conn, application: str, **cols) -> None:
    sets = ', '.join(f'{k}=%s' + ('::jsonb' if k == 'use_list_agents' else '') for k in cols)
    # the configuration generation moves with the list: heartbeats report drift until embedded bundles refresh
    conn.execute(f'UPDATE cc_applications SET {sets}{", " if sets else ""}use_list_version=use_list_version+1, '
                 'version=version+1, updated_at=NOW() WHERE application_id=%s', (*cols.values(), application))


def update(conn, workspace: str, application: str, body: Any, actor: str) -> Optional[dict]:
    """`{expected_version, mode?, add?: [asset_id], remove?: [asset_id]}`. Adding writes an explicit `read` grant on
    the asset to the application's principal (never beyond the workspace: the asset's catalog must be bound here and
    belong to the workspace's organization); removing deletes that grant. The mode is checked by Rust."""
    if not isinstance(body, dict) or set(body) - {'expected_version', 'mode', 'add', 'remove'} \
            or type(body.get('expected_version')) is not int:
        invalid('expected_version_required')
    add, remove = body.get('add') or [], body.get('remove') or []
    if not all(isinstance(x, list) and len(x) <= 200 and all(isinstance(a, str) for a in x) for x in (add, remove)):
        invalid('invalid_use_list_change')
    app = _app(conn, workspace, application, lock=True)
    if app is None:
        return None
    if int(app['version']) != body['expected_version']:
        raise _Conflict('use_list_version_conflict')
    if app['status'] != 'active':
        invalid('application_disabled')
    mode = body.get('mode', app['mode'])
    if mode not in options()['modes']:
        invalid('invalid_use_list_mode')
    from context_compiler import catalog_store
    org = _org(conn, workspace)
    bound = {a['asset_id'] for a in available(conn, workspace)}
    current = {g['asset_id']: g for g in granted(conn, workspace, app['principal_id'])}
    for asset in add:
        if asset not in bound:
            invalid('resource_not_available')
        row = conn.execute('SELECT c.org_id FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id=a.namespace_id '
                           'JOIN cc_catalogs c ON c.catalog_id=n.catalog_id WHERE a.asset_id=%s', (asset,)).fetchone()
        if row is None or row[0] != org:
            invalid('resource_not_available')
        if current.get(asset, {}).get('privilege') not in USE_PRIVILEGES:
            catalog_store.set_grant(conn, app['principal_id'], asset, 'read', actor)
    for asset in remove:
        if asset in current:
            catalog_store.revoke_grant(conn, app['principal_id'], asset)
    app['mode'] = mode
    core('use_list_validate', {'list': _list(conn, app, granted(conn, workspace, app['principal_id']))})
    _bump(conn, application, use_list_mode=mode)
    workspace_store.withdraw(conn)  # every replica drops its cached use list
    return view(conn, workspace, application)


def narrow(conn, workspace: str, application: str, agent: str, body: Any, actor: str) -> Optional[dict]:
    """`{expected_version, keep: [kind:name] | null}`: the agent's narrowing (null removes it, the agent then has the
    application's list). Rust refuses an entry the application does not have (`agent_cannot_widen`)."""
    if not isinstance(body, dict) or set(body) - {'expected_version', 'keep'} or type(body.get('expected_version')) is not int:
        invalid('expected_version_required')
    app = _app(conn, workspace, application, lock=True)
    if app is None:
        return None
    if agent not in (app['agents'] or {}):
        invalid('agent_not_registered')
    if int(app['version']) != body['expected_version']:
        raise _Conflict('use_list_version_conflict')
    facts = _list(conn, app, granted(conn, workspace, app['principal_id']))
    keep = body.get('keep')
    if keep is None:
        agents = {k: v for k, v in facts['agents'].items() if k != agent}
    else:
        agents = core('use_list_narrow', {'list': facts, 'agent': agent, 'keep': keep})['agents']
    _bump(conn, application, use_list_agents=json.dumps(agents))
    workspace_store.withdraw(conn)
    return view(conn, workspace, application)


def usage(conn, workspace: str) -> dict:
    """`{asset_id: number of applications in this workspace with an explicit use grant}` (for 'used by N')."""
    rows = conn.execute(
        """SELECT g.scope_id, COUNT(DISTINCT p.application_id) FROM cc_applications p
           JOIN cc_catalog_grants g ON g.principal = p.principal_id AND g.privilege = ANY(%s)
           JOIN cc_assets a ON a.asset_id = g.scope_id AND a.kind = ANY(%s)
           WHERE p.workspace_id = %s GROUP BY g.scope_id""", (list(USE_PRIVILEGES), list(KINDS), workspace)).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def deliver_skills(conn, workspace: str, principal: str, agent: Any = None) -> Optional[dict]:
    """The skills gate: the skills in catalogs bound to the workspace, each decided by Rust (`use_list_skills`) for the
    application (and `agent`). `enforce` returns only the delivered ones; `observe` returns all, flagging would-deny.
    Delivered and would-deny skills are counted (content-free) like tools. None: not an application credential."""
    from context_compiler import application_store
    app = application_store.resolve(conn, workspace, principal, agent)
    if app is None:
        return None
    lst = load_for_principal(conn, principal)
    if lst is None:
        return None
    skills = [a for a in available(conn, workspace) if a['kind'] == 'skill']
    names = sorted({a['name'] for a in skills})
    out = core('use_list_skills', {'list': lst, 'workspace': workspace, 'org': lst['org'], 'agent': agent,
                                   'skills': names})
    meta = {a['name']: a for a in skills}
    import time as _t
    minute = int(_t.time()) // 60 * 60
    pending: dict = {}
    delivered = []
    for s in out['skills']:
        if s['verdict'] in VERDICTS:  # delivered (allow), withheld (deny) or flagged (would_deny)
            k = (minute, workspace, lst['application'], SKILL_PREFIX + s['name'], s['verdict'], s.get('reason') or '')
            pending[k] = pending.get(k, 0) + 1
        if s['delivered']:
            m = meta.get(s['name']) or {}
            delivered.append({**s, 'asset_id': m.get('asset_id'), 'description': m.get('description')})
    if pending:
        upsert_minutes(conn, pending)
    return {'application_id': lst['application'], 'agent': agent, 'mode': out['mode'], 'versions': out['versions'],
            'skills': delivered, 'withheld': out['withheld'], 'would_deny': out['would_deny']}


def upsert_minutes(conn, pending: dict) -> int:
    """`{(minute_epoch_s, workspace, application, tool, verdict, reason): n}` added to the counters."""
    n = 0
    for (minute, ws, app, tool, verdict, reason), count in pending.items():
        if verdict not in VERDICTS:
            continue
        conn.execute("""INSERT INTO cc_application_use_minutes(minute,workspace_id,application_id,tool,verdict,reason,count)
                        VALUES (to_timestamp(%s),%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (minute,application_id,tool,verdict,reason)
                        DO UPDATE SET count = cc_application_use_minutes.count + EXCLUDED.count""",
                     (minute, ws, app, tool[:128], verdict, (reason or '')[:32], count))
        n += 1
    return n


def verdict_pairs(allowed: Iterable[str], withheld: Iterable[dict], observed: Iterable[dict]) -> list:
    """(tool, verdict, reason) triples for one gate decision: allowed keys, withheld by the use list (deny) and
    observe findings (would_deny). Only use-list reasons count as deny/would_deny here."""
    reasons = {'use_list_empty', 'not_in_use_list', 'agent_narrowed', 'cross_workspace', 'cross_org',
               'agent_required', 'use_list_unavailable',
               # CapMesh capability verdicts (cc_catalog::use_list::CAPABILITY_REASONS)
               'capability_suspended', 'capability_withdrawn', 'capability_rejected', 'capability_unknown',
               'capability_degraded', 'capability_not_approved', 'capmesh_unavailable'}
    out = [(k, 'allow', '') for k in allowed if isinstance(k, str) and k]
    out += [(w.get('key') or w.get('tool'), 'deny', w.get('reason')) for w in withheld or ()
            if isinstance(w, dict) and w.get('reason') in reasons]
    out += [(w.get('key') or w.get('tool'), 'would_deny', w.get('reason')) for w in observed or ()
            if isinstance(w, dict) and w.get('reason') in reasons]
    return [p for p in out if isinstance(p[0], str) and p[0]]
