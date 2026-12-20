"""Workspace-owned application identities and versioned agent configuration.

Credentials remain in the identity subsystem. No secrets are stored in configuration.
An application has one dedicated service principal; federation maps onto that same principal.
"""
from __future__ import annotations

import json
import re
import secrets

from context_compiler import idp_store, workspace_store, embedded_core
from context_compiler.workspace_api import _Conflict

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_application_defaults (
 workspace_id VARCHAR(48) PRIMARY KEY REFERENCES cc_workspaces(workspace_id),
 version BIGINT NOT NULL DEFAULT 1,
 config JSONB NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS cc_applications (
 application_id VARCHAR(48) PRIMARY KEY,
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 principal_id VARCHAR(255) NOT NULL UNIQUE REFERENCES cc_principals(principal_id),
 name VARCHAR(128) NOT NULL,
 environment VARCHAR(48) NOT NULL,
 client_profile VARCHAR(64) NOT NULL,
 status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
 version BIGINT NOT NULL DEFAULT 1,
 config JSONB NOT NULL DEFAULT '{}',
 agents JSONB NOT NULL DEFAULT '{}',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 created_by VARCHAR(255) NOT NULL,
 UNIQUE(workspace_id, name, environment)
);
CREATE TABLE IF NOT EXISTS cc_run_applications (
 run_id UUID PRIMARY KEY,
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 application_id VARCHAR(48) NOT NULL REFERENCES cc_applications(application_id),
 config_version BIGINT NOT NULL,
 config_snapshot JSONB NOT NULL,
 attributed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS cc_run_applications_app ON cc_run_applications(application_id, attributed_at);
ALTER TABLE cc_applications ADD COLUMN IF NOT EXISTS integration_mode VARCHAR(16) NOT NULL DEFAULT 'both' CHECK(integration_mode IN ('proxy','embedded','both'));

CREATE TABLE IF NOT EXISTS cc_application_proposals (
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 name VARCHAR(128) NOT NULL,
 framework VARCHAR(64) NOT NULL DEFAULT '',
 sdk_version VARCHAR(80) NOT NULL DEFAULT '',
 state VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','approved','dismissed')),
 seen_count BIGINT NOT NULL DEFAULT 1,
 first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 application_id VARCHAR(48),
 PRIMARY KEY(workspace_id, name)
);
CREATE TABLE IF NOT EXISTS cc_agent_proposals (
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 application_id VARCHAR(48) NOT NULL REFERENCES cc_applications(application_id),
 agent VARCHAR(64) NOT NULL,
 framework VARCHAR(64) NOT NULL DEFAULT '',
 sdk_version VARCHAR(80) NOT NULL DEFAULT '',
 state VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','approved','dismissed')),
 seen_count BIGINT NOT NULL DEFAULT 1,
 first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY(application_id, agent)
);
CREATE TABLE IF NOT EXISTS cc_agents (
 workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
 name VARCHAR(64) NOT NULL,
 owner VARCHAR(128),
 model VARCHAR(128),
 tools JSONB NOT NULL DEFAULT '[]',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 created_by VARCHAR(255) NOT NULL DEFAULT 'migration',
 PRIMARY KEY(workspace_id, name)
);
CREATE TABLE IF NOT EXISTS cc_agent_applications (
 workspace_id VARCHAR(48) NOT NULL,
 agent_name VARCHAR(64) NOT NULL,
 application_id VARCHAR(48) NOT NULL REFERENCES cc_applications(application_id),
 linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY(workspace_id, agent_name, application_id),
 FOREIGN KEY(workspace_id, agent_name) REFERENCES cc_agents(workspace_id, name)
);
CREATE INDEX IF NOT EXISTS cc_agent_applications_app ON cc_agent_applications(application_id);
CREATE TABLE IF NOT EXISTS cc_run_agents (
 run_id UUID NOT NULL,
 agent_name VARCHAR(128) NOT NULL,
 workspace_id VARCHAR(48) NOT NULL,
 application_id VARCHAR(48) NOT NULL,
 requests BIGINT NOT NULL DEFAULT 0,
 cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
 recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY(run_id, agent_name)
);
CREATE INDEX IF NOT EXISTS cc_run_agents_agent ON cc_run_agents(workspace_id, agent_name, application_id);
-- how the run reached the control plane: 'embedded' (the embedded runtime's agent executions) or 'proxy' (a proxied client's run)
ALTER TABLE cc_run_agents ADD COLUMN IF NOT EXISTS source VARCHAR(8) NOT NULL DEFAULT 'embedded' CHECK(source IN ('embedded','proxy'));
ALTER TABLE cc_run_agents ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
CREATE INDEX IF NOT EXISTS cc_run_agents_seen ON cc_run_agents(workspace_id, application_id, agent_name, last_seen_at DESC) WHERE source='proxy';
-- backfill: every agent registered on an application's map becomes one workspace identity linked to it (re-runnable)
INSERT INTO cc_agents(workspace_id, name)
 SELECT DISTINCT a.workspace_id, k FROM cc_applications a, jsonb_object_keys(a.agents) k WHERE length(k) <= 64
 ON CONFLICT DO NOTHING;
INSERT INTO cc_agent_applications(workspace_id, agent_name, application_id)
 SELECT a.workspace_id, k, a.application_id FROM cc_applications a, jsonb_object_keys(a.agents) k WHERE length(k) <= 64
 ON CONFLICT DO NOTHING;
"""
FIELDS = 'application_id, workspace_id, principal_id, name, environment, client_profile, status, version, config, agents, integration_mode'
KEYS = FIELDS.split(', ')
ID = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')


def invalid(code):
    raise workspace_store.WorkspaceWriteError(code)


def _configuration_core(action, value):
    out = embedded_core.handle('application_config', action=action, input=value)
    if out.get('ok') is not True:
        code = out.get('error', 'configuration_core_unavailable')
        if code == 'invalid_request':
            invalid('invalid_application_config')
        if code.startswith('invalid_'):
            invalid(code)
        raise RuntimeError('configuration_core_unavailable')
    return out


def configuration(value):
    """Rust validates supported settings; Python marshals the result without a fallback."""
    config = _configuration_core('validate', value)['config']
    from context_compiler.eval_metric_library import check_metric_settings
    code = check_metric_settings(((config.get('evaluation') or {}).get('metrics')))
    if code:
        invalid(code)
    return config


def defaults(conn, workspace):
    row = conn.execute('SELECT version,config FROM cc_application_defaults WHERE workspace_id=%s', (workspace,)).fetchone()
    return {'version': row[0], 'config': row[1]} if row else {'version': 0, 'config': {}}


def set_defaults(conn, workspace, body):
    if set(body) != {'expected_version', 'config'} or type(body['expected_version']) is not int:
        invalid('expected_version_required')
    config = configuration(body['config'])
    conn.execute('SELECT workspace_id FROM cc_workspaces WHERE workspace_id=%s FOR UPDATE', (workspace,)).fetchone()
    old = defaults(conn, workspace)
    if old['version'] != body['expected_version']:
        raise _Conflict('application_version_conflict')
    conn.execute('INSERT INTO cc_application_defaults(workspace_id,version,config) VALUES (%s,1,%s::jsonb) ON CONFLICT(workspace_id) DO UPDATE SET version=cc_application_defaults.version+1,config=excluded.config', (workspace, json.dumps(config)))
    workspace_store.withdraw(conn)
    return defaults(conn, workspace)


def inherit(base, override):
    """Rust resolves inherited ceilings, permissions and required metric thresholds."""
    return _configuration_core('inherit', {'base': base, 'override': override})['config']


def effective_configuration(conn, workspace, application, agent=None, *, department_policy=None):
    from context_compiler import department_store
    department = department_policy or department_store.workspace_policy(conn, workspace)
    workspace_defaults = department.get('workspace_defaults') or defaults(conn, workspace)
    layers = [workspace_defaults['config'], application['config']]
    if agent is not None:
        layers.append(application['agents'][agent])
    resolved = _configuration_core('policy_resolve', {'policy': department['policy'], 'layers': layers})
    return {'effective_config': resolved['config'], 'workspace_config_version': workspace_defaults['version'],
            'department_policy': {k: v for k, v in department.items() if k != 'workspace_defaults'},
            'policy_semantics': resolved['semantics']}


def agent_configuration(value):
    """Rust validates the registered-agent map and each agent's configuration."""
    agents = _configuration_core('agents', value)['agents']
    from context_compiler.eval_metric_library import check_metric_settings
    for config in agents.values():
        code = check_metric_settings(((config.get('evaluation') or {}).get('metrics')))
        if code:
            invalid(code)
    return agents


def _sync_agents(conn, workspace, application, agents, actor):
    from context_compiler import agent_registry
    agent_registry.sync_application(conn, workspace, application, list(agents), actor)


def view(row):
    return dict(zip(KEYS, row)) if row else None


def get(conn, workspace, application):
    return view(conn.execute(f'SELECT {FIELDS} FROM cc_applications WHERE workspace_id=%s AND application_id=%s',
                             (workspace, application)).fetchone())


def attribute_run(conn, run_id, application):
    """Immutable first configuration and ownership; caller's transaction contains the run too."""
    existing = conn.execute('SELECT application_id FROM cc_run_applications WHERE run_id=%s::uuid', (run_id,)).fetchone()
    if existing and (application is None or existing[0] != application['application_id']):
        invalid('run_application_mismatch')
    if application is None:
        return
    conn.execute('INSERT INTO cc_run_applications(run_id,workspace_id,application_id,config_version,config_snapshot) VALUES (%s::uuid,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING',
                 (run_id, application['workspace_id'], application['application_id'], application['version'],
                  json.dumps({'config': application.get('effective_config', application['config']),
                              'workspace_config_version': application.get('workspace_config_version', 0),
                              'department_policy': application.get('department_policy'),
                              'agents': application['agents']})))
    # Read again after conflict resolution so two concurrent applications cannot claim the same run.
    owner = conn.execute('SELECT application_id FROM cc_run_applications WHERE run_id=%s::uuid', (run_id,)).fetchone()
    if owner[0] != application['application_id']:
        invalid('run_application_mismatch')


def recent_runs(conn, workspace, application):
    return [{'run_id': str(r[0]), 'config_version': r[1], 'attributed_at': r[2].isoformat()}
            for r in conn.execute('SELECT run_id,config_version,attributed_at FROM cc_run_applications WHERE workspace_id=%s AND application_id=%s ORDER BY attributed_at DESC LIMIT 20',
                                  (workspace, application)).fetchall()]


def usage(conn, workspace, since=None):
    """{application_id: {runs, last_used, cost_usd, requests}} under the shared definitions (cc_observe::metric_defs):
    `runs` = top-level runs attributed to the application (a sub-agent run counts under its root), `requests` and
    `cost_usd` = the priced usage rows of those runs' families (the same pricing the Cost view uses). `since` limits
    runs by the root's start and usage by its timestamp; None = lifetime."""
    from datetime import datetime, timezone
    from context_compiler import cost_store, metric_defs, spend as sp
    root = 'COALESCE(r.parent_run_id, a.run_id)'
    where, params = 'a.workspace_id=%(ws)s', {'ws': workspace, 'since': since or datetime(1970, 1, 1, tzinfo=timezone.utc)}
    if since is not None:
        where += f' AND COALESCE(t.{metric_defs.anchor_column("runs")}, a.attributed_at) >= %(since)s'
    rows = conn.execute(
        f'SELECT a.application_id, COUNT(DISTINCT {root}), MAX(a.attributed_at) FROM cc_run_applications a '
        f'LEFT JOIN cc_runs r ON r.run_id=a.run_id LEFT JOIN cc_runs t ON t.run_id={root} WHERE {where} GROUP BY 1',
        params).fetchall()
    priced = sp.spend(conn, sp.WINDOW_PRE, 'ra.application_id', params,
                      post=sp.WINDOW_POST + ' AND ra.workspace_id=%(ws)s',
                      join=cost_store.USAGE_JOIN + ' JOIN cc_run_applications ra ON ra.run_id = COALESCE(r.parent_run_id, r.run_id)')
    out = {r[0]: {'runs': int(r[1]), 'last_used': r[2].isoformat(), 'cost_usd': 0.0, 'requests': 0} for r in rows}
    for app, s in priced.items():
        if app in out:
            out[app].update(cost_usd=round(float(s['cost_usd']), 6), requests=int(s['requests']))
    return out


def runs(conn, workspace, application, limit=100):
    """The runs attributed to one application, newest first, with each run's own cost (None when the application is unknown)."""
    if get(conn, workspace, application) is None:
        return None
    return [{'run_id': str(r[0]), 'attributed_at': r[1].isoformat(), 'cost_usd': float(r[2] or 0), 'requests': int(r[3] or 0)}
            for r in conn.execute(
                'SELECT a.run_id, a.attributed_at, r.cost_usd, r.requests FROM cc_run_applications a '
                'LEFT JOIN cc_runs r ON r.run_id=a.run_id WHERE a.workspace_id=%s AND a.application_id=%s '
                'ORDER BY a.attributed_at DESC LIMIT %s', (workspace, application, max(1, min(int(limit), 1000)))).fetchall()]


def list_applications(conn, workspace):
    return [view(row) for row in conn.execute(f'SELECT {FIELDS} FROM cc_applications WHERE workspace_id=%s ORDER BY name, environment LIMIT 1000', (workspace,)).fetchall()]


def create(conn, workspace, body, actor):
    if set(body) - {'name', 'environment', 'client_profile', 'config', 'agents', 'integration_mode'}:
        invalid('unknown_application_field')
    name, env, profile = body.get('name'), body.get('environment', 'production'), body.get('client_profile')
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        invalid('invalid_application_name')
    if not isinstance(env, str) or not ID.fullmatch(env) or len(env) > 48:
        invalid('invalid_environment')
    if not isinstance(profile, str) or not ID.fullmatch(profile):
        invalid('invalid_client_profile')
    mode = body.get('integration_mode', 'both')
    if mode not in ('proxy', 'embedded', 'both'):
        invalid('invalid_integration_mode')
    config, agents = configuration(body.get('config', {})), agent_configuration(body.get('agents', {}))
    # Serialize workspace onboarding to make duplicate detection and principal creation atomic.
    ws = conn.execute("SELECT workspace_id FROM cc_workspaces WHERE workspace_id=%s AND status='active' FOR UPDATE", (workspace,)).fetchone()
    if not ws:
        invalid('workspace_not_found')
    if conn.execute('SELECT 1 FROM cc_applications WHERE workspace_id=%s AND name=%s AND environment=%s', (workspace, name.strip(), env)).fetchone():
        raise _Conflict('application_exists')
    principal = 'sp_' + secrets.token_hex(6)
    conn.execute("INSERT INTO cc_principals(principal_id,kind,display_name,created_by) VALUES (%s,'service_principal',%s,%s)", (principal, name.strip(), actor))
    workspace_store.set_member(conn, workspace, principal, 'user', actor)
    # the application's own project: a call with no X-CC-Project header runs in it (embedded and proxied alike), so the
    # credential works the moment it is issued
    from context_compiler import project_store
    project_store.personal_project(conn, workspace, principal)
    aid = 'app_' + secrets.token_hex(8)
    conn.execute('INSERT INTO cc_applications(application_id,workspace_id,principal_id,name,environment,client_profile,config,agents,created_by) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s)',
                 (aid, workspace, principal, name.strip(), env, profile, json.dumps(config), json.dumps(agents), actor))
    conn.execute('UPDATE cc_applications SET integration_mode=%s WHERE application_id=%s', (mode, aid))
    _sync_agents(conn, workspace, aid, agents, actor)
    return get(conn, workspace, aid)


def update(conn, workspace, application, body, actor):
    if set(body) - {'expected_version', 'config', 'agents', 'status', 'integration_mode'} or type(body.get('expected_version')) is not int:
        invalid('expected_version_required')
    old = conn.execute(f'SELECT {FIELDS} FROM cc_applications WHERE workspace_id=%s AND application_id=%s FOR UPDATE', (workspace, application)).fetchone()
    if not old:
        return None
    old = view(old)
    if old['version'] != body['expected_version']:
        raise _Conflict('application_version_conflict')
    status = body.get('status', old['status'])
    if status not in ('active', 'disabled'):
        invalid('invalid_application_status')
    # how the application reaches the control plane (embedded SDK, proxy or both): changeable, so `cc init --hybrid` can add the
    # proxy to an application first wired as embedded without making a second application
    mode = body.get('integration_mode', old['integration_mode'])
    if mode not in ('proxy', 'embedded', 'both'):
        invalid('invalid_integration_mode')
    config = configuration(body.get('config', old['config']))
    agents = agent_configuration(body.get('agents', old['agents']))
    conn.execute('UPDATE cc_applications SET config=%s::jsonb, agents=%s::jsonb,status=%s,integration_mode=%s,version=version+1,updated_at=NOW() WHERE application_id=%s', (json.dumps(config), json.dumps(agents), status, mode, application))
    conn.execute('UPDATE cc_principals SET status=%s WHERE principal_id=%s', (status, old['principal_id']))
    _sync_agents(conn, workspace, application, agents, actor)
    if status == 'disabled':
        workspace_store.revoke_principal_tokens(conn, [old['principal_id']], actor)
    workspace_store.withdraw(conn)
    return get(conn, workspace, application)


def resolve(conn, workspace, principal, agent=None):
    app = view(conn.execute(f'SELECT {FIELDS} FROM cc_applications WHERE principal_id=%s', (principal,)).fetchone())
    if app is None:
        return None
    if app['workspace_id'] != workspace or app['status'] != 'active':
        invalid('application_not_permitted')
    if agent is not None and agent not in app['agents']:
        invalid('agent_not_registered')
    return {**app, 'agent_id': agent, **effective_configuration(conn, workspace, app, agent)}
