"""Authenticated, bounded runtime presence. Heartbeats prove contact, never task success."""
import json
import logging
from functools import lru_cache
import time

from context_compiler import application_store as applications, workspace_store, embedded_core

logger = logging.getLogger('context_compiler.agent_presence')

SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS cc_application_workspace_identity ON cc_applications(application_id,workspace_id);
CREATE TABLE IF NOT EXISTS cc_agent_instances (
 workspace_id VARCHAR(48) NOT NULL,
 application_id VARCHAR(48) NOT NULL,
 agent_id VARCHAR(64) NOT NULL,
 instance_id VARCHAR(64) NOT NULL,
 sdk_version VARCHAR(80) NOT NULL,
 config_version BIGINT NOT NULL,
 workspace_config_version BIGINT NOT NULL,
 sequence BIGINT NOT NULL,
 first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 health JSONB NOT NULL DEFAULT '{}',
 PRIMARY KEY(application_id,agent_id,instance_id),
 FOREIGN KEY(application_id,workspace_id) REFERENCES cc_applications(application_id,workspace_id)
);
CREATE INDEX IF NOT EXISTS cc_agent_instances_workspace_seen ON cc_agent_instances(workspace_id,last_seen DESC);
"""
def decide(action, **input):
    """Marshal the presence contract; unsupported cores fail closed without a Python fallback."""
    out = embedded_core.handle('agent_presence', action=action, input=input)
    if out.get('ok') is not True:
        code = out.get('error', 'presence_core_unavailable')
        if code in ('invalid_agent_heartbeat', 'agent_not_registered', 'application_not_permitted', 'agent_instance_limit',
                    'invalid_agent_proposal', 'proposal_limit'):
            raise workspace_store.WorkspaceWriteError(code)
        raise RuntimeError('presence_core_unavailable')
    return out


@lru_cache(maxsize=1)
def policy():
    return decide('policy')


def beat(conn, workspace, principal, body):
    # SQL supplies authenticated facts; Rust owns validation and registration decisions.
    app = applications.resolve(conn, workspace, principal)
    if app is None:
        raise workspace_store.WorkspaceWriteError('application_not_registered')
    conn.execute('SELECT application_id FROM cc_applications WHERE application_id=%s FOR UPDATE', (app['application_id'],))
    app = applications.resolve(conn, workspace, principal)
    body = decide('validate', body=body, facts={'active': app['status'] == 'active',
        'registered_agents': list(app['agents']), 'config_version': app['version'],
        'workspace_config_version': app['workspace_config_version']})['body']
    agent, instance, sdk, health = body['agent'], body['instance_id'], body['sdk_version'], body['health']
    limits = policy()
    conn.execute("DELETE FROM cc_agent_instances WHERE application_id=%s AND last_seen < NOW()-%s*INTERVAL '1 second'",
                 (app['application_id'], limits['retention_s']))
    exists = conn.execute('SELECT sequence FROM cc_agent_instances WHERE application_id=%s AND agent_id=%s AND instance_id=%s',
                          (app['application_id'], agent or '', instance)).fetchone()
    count = conn.execute('SELECT COUNT(*) FROM cc_agent_instances WHERE application_id=%s', (app['application_id'],)).fetchone()[0]
    if not exists and count >= limits['max_instances_per_application']:
        # a scale-to-zero host (AgentCore Runtime) starts a new instance per session: at the cap, instances unseen for an hour
        # make room (they are long past 'not seen recently'); the cap itself, and the refusal when full of live ones, stay Rust's
        conn.execute("DELETE FROM cc_agent_instances WHERE application_id=%s AND last_seen < NOW()-INTERVAL '1 hour'", (app['application_id'],))
        count = conn.execute('SELECT COUNT(*) FROM cc_agent_instances WHERE application_id=%s', (app['application_id'],)).fetchone()[0]
    admission = decide('admit', instances=count, previous_sequence=exists[0] if exists else None, sequence=body['sequence'])
    if not admission['write']:
        return {'ok': True, 'application_id': app['application_id'], 'agent_id': agent,
                'heartbeat_interval_s': limits['heartbeat_interval_s'], 'now': time.time()}
    conn.execute('''INSERT INTO cc_agent_instances(workspace_id,application_id,agent_id,instance_id,sdk_version,
        config_version,workspace_config_version,sequence,health) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        ON CONFLICT(application_id,agent_id,instance_id) DO UPDATE SET sdk_version=excluded.sdk_version,
        config_version=excluded.config_version,workspace_config_version=excluded.workspace_config_version,
        sequence=excluded.sequence,health=excluded.health,last_seen=NOW()
        WHERE cc_agent_instances.sequence < excluded.sequence''',
        (workspace, app['application_id'], agent or '', instance, sdk, body['config_version'], body['workspace_config_version'], body['sequence'], json.dumps(health)))
    return {'ok': True, 'application_id': app['application_id'], 'agent_id': agent,
            'heartbeat_interval_s': limits['heartbeat_interval_s'], 'now': time.time()}


def listing(conn, workspace):
    from context_compiler import department_store
    limits = policy()
    instances = {}
    for row in conn.execute('''SELECT application_id,agent_id,instance_id,sdk_version,config_version,
        workspace_config_version,first_seen,last_seen,health,EXTRACT(EPOCH FROM NOW()-last_seen)
        FROM cc_agent_instances WHERE workspace_id=%s ORDER BY last_seen DESC LIMIT %s''', (workspace, limits['max_instance_rows'])).fetchall():
        app, agent, instance, sdk, cv, wv, first, last, health, age = row
        instances.setdefault((app, agent), []).append({'instance_id': instance, 'sdk_version': sdk,
            'config_version': cv, 'workspace_config_version': wv, 'first_seen': first.isoformat(),
            'last_seen': last.isoformat(), 'health': health, 'age_s': float(age)})
    # proxied activity per application and agent name (evidence only: it never moves `connection`)
    proxied = {}
    for app, agent, age, runs24, reqs24 in conn.execute('''SELECT application_id, agent_name, EXTRACT(EPOCH FROM NOW()-MAX(last_seen_at)),
        COUNT(DISTINCT run_id) FILTER (WHERE last_seen_at > NOW()-INTERVAL '24 hours'),
        COALESCE(SUM(requests) FILTER (WHERE last_seen_at > NOW()-INTERVAL '24 hours'),0)
        FROM cc_run_agents WHERE workspace_id=%s AND source='proxy' AND last_seen_at > NOW()-INTERVAL '30 days'
        GROUP BY 1,2 ORDER BY MAX(last_seen_at) DESC LIMIT %s''',
                                                        (workspace, limits['max_roster_rows'])).fetchall():
        proxied.setdefault(app, {})[agent] = (None if age is None else float(age), int(runs24), int(reqs24))
    # observe-only agents: every run of the agent in 30 days carries the observe_only source step (an OTLP or Bedrock trace
    # import); bounded like the proxied read above and scoped by the agent rows' workspace
    observed = set()
    try:
        with conn.transaction():
            for app, agent in conn.execute('''SELECT g.application_id, g.agent_name FROM cc_run_agents g
                JOIN cc_runs r ON r.run_id=g.run_id WHERE g.workspace_id=%s AND r.started_at > NOW()-INTERVAL '30 days'
                GROUP BY 1,2 HAVING count(DISTINCT g.run_id) = count(DISTINCT g.run_id) FILTER (WHERE EXISTS
                    (SELECT 1 FROM cc_trace_steps s WHERE s.run_id=g.run_id AND s.component='observe_only'))
                LIMIT %s''', (workspace, limits['max_roster_rows'])).fetchall():
                observed.add((app, agent))
    except Exception as e:  # noqa: BLE001 - a badge is a convenience
        logger.warning('observe-only agents not read: %s', type(e).__name__)
    department = department_store.workspace_policy(conn, workspace)
    defaults = department.get('workspace_defaults') or applications.defaults(conn, workspace)
    latest_runs = {app: str(run) for app, run in conn.execute('''SELECT a.application_id,r.run_id
        FROM cc_applications a JOIN LATERAL (SELECT run_id FROM cc_run_applications
            WHERE application_id=a.application_id AND workspace_id=a.workspace_id ORDER BY attributed_at DESC LIMIT 1) r ON TRUE
        WHERE a.workspace_id=%s''', (workspace,)).fetchall()}
    evidence = {app: (runs, tools, evals) for app, runs, tools, evals in conn.execute('''SELECT a.application_id,
        (SELECT COUNT(*) FROM cc_run_applications r WHERE r.application_id=a.application_id AND r.workspace_id=a.workspace_id),
        (SELECT COUNT(*) FROM cc_exec_events e JOIN cc_run_applications r ON r.run_id=e.run_id
            WHERE r.application_id=a.application_id AND e.workspace_id=a.workspace_id AND e.type='tool'),
        (SELECT COUNT(*) FROM cc_eval_runs v JOIN cc_run_applications r
            ON r.run_id::text=v.target_config->'recorded_evaluation'->>'source_run_id'
            WHERE r.application_id=a.application_id AND v.workspace_id=a.workspace_id)
        FROM cc_applications a WHERE a.workspace_id=%s''', (workspace,)).fetchall()}
    from context_compiler import runtime_store
    runtime = runtime_store.get_runtime(conn, workspace) or {}
    embedded_permitted = runtime.get('placement') == 'proxy_or_embedded'
    rows = []
    apps = applications.list_applications(conn, workspace)
    for app in apps:
        agent_ids = set(app['agents']) | {key[1] for key in instances if key[0] == app['application_id']}
        by_name = proxied.get(app['application_id'], {}) if app['integration_mode'] in ('proxy', 'both') else {}
        agent_ids |= set(by_name)
        # An application runtime is distinct from a named agent. Never turn its heartbeat into all agents being online.
        # Its own row (rt.connect() without an agent) is listed when it has no named agents or has reported itself.
        if not app['agents'] or (app['application_id'], '') in instances:
            agent_ids.add('')
        for agent in sorted(agent_ids):
            found = instances.get((app['application_id'], agent), [])
            status = decide('status', instances=[{key: i[key] for key in ('age_s', 'config_version', 'workspace_config_version')} for i in found],
                expected_config_version=app['version'], expected_workspace_config_version=defaults['version'])
            for instance, verdict in zip(found, status['instances']):
                instance.update(verdict)
                instance.pop('age_s', None)
            effective = applications.effective_configuration(conn, workspace, app,
                agent if agent in app['agents'] else None, department_policy=department)
            config = effective['effective_config']
            runs, tools, evals = evidence.get(app['application_id'], (0, 0, 0))
            stage = decide('onboarding', integration_mode=app['integration_mode'],
                application_active=app['status'] == 'active', embedded_permitted=embedded_permitted,
                connection=status['connection'], runs=runs, tool_events=tools, evaluations=evals)
            stage.pop('ok', None)
            row_activity = None
            if app['integration_mode'] in ('proxy', 'both'):
                facts = [by_name.get(agent, (None, 0, 0))] if agent else list(by_name.values())
                ages = [f[0] for f in facts if f[0] is not None]
                row_activity = decide('proxy_activity', last_request_age_s=min(ages) if ages else None,
                                      runs_24h=sum(f[1] for f in facts), requests_24h=sum(f[2] for f in facts))
                row_activity.pop('ok', None)
            rows.append({'application_id': app['application_id'], 'application_name': app['name'],
                'environment': app['environment'], 'application_status': app['status'],
                'integration_mode': app['integration_mode'], 'agent_id': agent or None,
                'registered': not agent or agent in app['agents'], 'connection': status['connection'], 'connected_instances': status['connected_instances'], 'current_instances': status['current_instances'],
                'expected_config_version': app['version'], 'expected_workspace_config_version': defaults['version'],
                'last_seen': found[0]['last_seen'] if found else None, 'instances': found[:limits['max_instances_shown']],
                'instance_count': len(found), 'instances_truncated': len(found) > limits['max_instances_shown'],
                'latest_application_run_id': latest_runs.get(app['application_id']),
                'evaluation': config.get('evaluation', {}), 'onboarding': stage,
                'sdk_version': found[0]['sdk_version'] if found else None,
                'config_version': found[0]['config_version'] if found else None,
                'policy_inheritance': {'department': effective['department_policy'],
                    'workspace_config_version': effective['workspace_config_version'],
                    'semantics': effective['policy_semantics']}})
            if agent and (app['application_id'], agent) in observed:
                rows[-1]['observe_only'] = True
            if row_activity is not None:
                rows[-1]['proxy_activity'] = row_activity
            if len(rows) > limits['max_roster_rows']:
                break
        if len(rows) > limits['max_roster_rows']:
            break
    return {'agents': rows[:limits['max_roster_rows']], 'truncated': len(rows) > limits['max_roster_rows'] or sum(map(len, instances.values())) >= limits['max_instance_rows'] or len(apps) >= 1000,
            'heartbeat_interval_s': limits['heartbeat_interval_s'], 'connected_within_s': limits['connected_within_s'], 'delayed_within_s': limits['delayed_within_s'], 'server_time': time.time()}
