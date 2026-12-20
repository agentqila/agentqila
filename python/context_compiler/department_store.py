"""Organization-owned departments and workspace ownership; no implicit access grants."""
from __future__ import annotations

import hashlib
import json
import re
import secrets

from context_compiler import catalog, catalog_store, workspace_store as ws
from context_compiler.workspace_api import _Conflict

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_departments (
 department_id VARCHAR(48) PRIMARY KEY,
 org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
 name VARCHAR(128) NOT NULL,
 description VARCHAR(500) NOT NULL DEFAULT '',
 status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
 is_default BOOLEAN NOT NULL DEFAULT FALSE,
 version BIGINT NOT NULL DEFAULT 1,
 created_by VARCHAR(255) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE(department_id,org_id), UNIQUE(org_id,name)
);
CREATE UNIQUE INDEX IF NOT EXISTS cc_department_default ON cc_departments(org_id) WHERE is_default;
CREATE UNIQUE INDEX IF NOT EXISTS cc_workspace_org_identity ON cc_workspaces(workspace_id,org_id);
CREATE TABLE IF NOT EXISTS cc_workspace_departments (
 workspace_id VARCHAR(48) PRIMARY KEY,
 org_id VARCHAR(48) NOT NULL,
 department_id VARCHAR(48) NOT NULL,
 version BIGINT NOT NULL DEFAULT 1,
 updated_by VARCHAR(255) NOT NULL,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 FOREIGN KEY(workspace_id,org_id) REFERENCES cc_workspaces(workspace_id,org_id),
 FOREIGN KEY(department_id,org_id) REFERENCES cc_departments(department_id,org_id)
);
CREATE INDEX IF NOT EXISTS cc_department_workspaces ON cc_workspace_departments(department_id);
CREATE TABLE IF NOT EXISTS cc_onboarding_requests (
 org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
 request_id VARCHAR(64) NOT NULL,
 payload_hash CHAR(64) NOT NULL,
 workspace_id VARCHAR(48) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY(org_id,request_id),
 FOREIGN KEY(workspace_id,org_id) REFERENCES cc_workspaces(workspace_id,org_id)
);
CREATE TABLE IF NOT EXISTS cc_department_budgets (
 department_id VARCHAR(48) PRIMARY KEY REFERENCES cc_departments(department_id),
 org_id VARCHAR(48) NOT NULL,
 limit_usd NUMERIC(14,2) NOT NULL CHECK (limit_usd > 0 AND limit_usd <= 10000000),
 warn_pct SMALLINT NOT NULL DEFAULT 80 CHECK (warn_pct BETWEEN 1 AND 100),
 enforce VARCHAR(8) NOT NULL DEFAULT 'warn' CHECK (enforce IN ('warn', 'block')),
 period VARCHAR(8) NOT NULL DEFAULT 'month' CHECK (period IN ('month')),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_by VARCHAR(255) NOT NULL DEFAULT 'system'
);
ALTER TABLE cc_departments ADD COLUMN IF NOT EXISTS policy JSONB NOT NULL DEFAULT '{"schema_version":1}';
ALTER TABLE cc_departments ADD COLUMN IF NOT EXISTS policy_version BIGINT NOT NULL DEFAULT 0;
ALTER TABLE cc_departments ADD COLUMN IF NOT EXISTS updated_by_policy VARCHAR(255);
"""
# Backfill separately: explicit org_id expression keeps organization boundaries intact.
BACKFILL = """
INSERT INTO cc_departments(department_id,org_id,name,is_default,created_by)
 SELECT 'dep_' || md5(org_id),org_id,'General',TRUE,'migration' FROM cc_organizations
 ON CONFLICT DO NOTHING;
INSERT INTO cc_workspace_departments(workspace_id,org_id,department_id,updated_by)
 SELECT w.workspace_id,w.org_id,d.department_id,'migration' FROM cc_workspaces w
 JOIN cc_departments d ON d.org_id=w.org_id AND d.is_default
 ON CONFLICT(workspace_id) DO NOTHING;
"""


def ensure_schema(conn):
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)
    conn.execute(BACKFILL)


def unmapped_workspaces(conn):
    """Workspace ids with no department mapping (the invariant is one per workspace; empty when healthy)."""
    return [r[0] for r in conn.execute('SELECT w.workspace_id FROM cc_workspaces w LEFT JOIN cc_workspace_departments m ON m.workspace_id=w.workspace_id WHERE m.workspace_id IS NULL ORDER BY 1').fetchall()]


def default_department(conn, org):
    conn.execute("INSERT INTO cc_departments(department_id,org_id,name,is_default,created_by) VALUES (%s,%s,'General',TRUE,'system') ON CONFLICT DO NOTHING",
                 ('dep_' + hashlib.md5(org.encode()).hexdigest(), org))
    row = conn.execute('SELECT department_id FROM cc_departments WHERE org_id=%s AND is_default', (org,)).fetchone()
    if not row:
        raise ws.WorkspaceWriteError('default_department_unavailable')
    return row[0]


def listing(conn, org):
    return [dict(zip(('id', 'name', 'description', 'status', 'is_default', 'version', 'workspaces'), row))
            for row in conn.execute('SELECT d.department_id,d.name,d.description,d.status,d.is_default,d.version,(SELECT COUNT(*) FROM cc_workspace_departments m WHERE m.department_id=d.department_id) FROM cc_departments d WHERE d.org_id=%s ORDER BY d.is_default DESC,d.name', (org,)).fetchall()]


def create(conn, org, body, actor):
    if not isinstance(body, dict) or set(body) - {'name', 'description'}:
        raise ws.WorkspaceWriteError('invalid_department_fields')
    name, description = ws._name(body.get('name')), ws._description(body.get('description'))
    conn.execute('SELECT org_id FROM cc_organizations WHERE org_id=%s FOR UPDATE', (org,))
    if conn.execute('SELECT 1 FROM cc_departments WHERE org_id=%s AND lower(name)=lower(%s)', (org, name)).fetchone():
        raise _Conflict('department_exists')
    did = 'dep_' + secrets.token_hex(12)
    conn.execute('INSERT INTO cc_departments(department_id,org_id,name,description,created_by) VALUES (%s,%s,%s,%s,%s)', (did, org, name, description, actor))
    catalog_store._bump(conn)
    return next(d for d in listing(conn, org) if d['id'] == did)


def update(conn, org, department, body, actor):
    if not isinstance(body, dict) or set(body) - {'expected_version', 'name', 'description', 'status'} or type(body.get('expected_version')) is not int:
        raise ws.WorkspaceWriteError('expected_version_required')
    conn.execute('SELECT org_id FROM cc_organizations WHERE org_id=%s FOR UPDATE', (org,))
    row = conn.execute('SELECT name,description,status,is_default,version FROM cc_departments WHERE org_id=%s AND department_id=%s FOR UPDATE', (org, department)).fetchone()
    if not row:
        return None
    if row[4] != body['expected_version']:
        raise _Conflict('department_version_conflict')
    name = ws._name(body.get('name', row[0]))
    description = ws._description(body.get('description', row[1]))
    status = body.get('status', row[2])
    if status not in ('active', 'archived') or row[3] and (status != 'active' or name != row[0]):
        raise ws.WorkspaceWriteError('invalid_department_status_or_default_name')
    if status == 'archived' and conn.execute('SELECT 1 FROM cc_workspace_departments WHERE department_id=%s LIMIT 1', (department,)).fetchone():
        raise _Conflict('department_has_workspaces')
    if conn.execute('SELECT 1 FROM cc_departments WHERE org_id=%s AND lower(name)=lower(%s) AND department_id<>%s', (org, name, department)).fetchone():
        raise _Conflict('department_exists')
    conn.execute('UPDATE cc_departments SET name=%s,description=%s,status=%s,version=version+1,updated_at=NOW() WHERE department_id=%s', (name, description, status, department))
    catalog_store._bump(conn)
    ws.withdraw(conn)
    return next(d for d in listing(conn, org) if d['id'] == department)


def mapping(conn, workspace):
    row = conn.execute('SELECT m.department_id,d.name,m.version,m.org_id FROM cc_workspace_departments m JOIN cc_departments d ON d.department_id=m.department_id WHERE m.workspace_id=%s', (workspace,)).fetchone()
    return dict(zip(('department_id', 'department_name', 'department_version', 'org_id'), row)) if row else None


def policy(conn, org, department):
    row = conn.execute('SELECT policy,policy_version FROM cc_departments WHERE org_id=%s AND department_id=%s', (org, department)).fetchone()
    return {'department_id': department, 'policy': row[0], 'policy_version': row[1]} if row else None


def workspace_policy(conn, workspace):
    # One statement reads policy and its SDK generation in the same MVCC snapshot.
    row = conn.execute('SELECT d.department_id,d.policy,d.policy_version,m.version,COALESCE(a.version,0),COALESCE(a.config,\'{}\'::jsonb) FROM cc_workspace_departments m JOIN cc_departments d ON d.department_id=m.department_id LEFT JOIN cc_application_defaults a ON a.workspace_id=m.workspace_id WHERE m.workspace_id=%s', (workspace,)).fetchone()
    if not row:
        return {'policy': {'schema_version': 1}, 'policy_version': 0}
    return {**dict(zip(('department_id', 'policy', 'policy_version', 'mapping_version'), row[:4])),
            'workspace_defaults': {'version': row[4], 'config': row[5]}}


def set_policy(conn, org, department, body, actor):
    from context_compiler.application_store import _configuration_core
    if not isinstance(body, dict) or set(body) != {'expected_version', 'policy'} or type(body.get('expected_version')) is not int:
        raise ws.WorkspaceWriteError('expected_version_required')
    value = _configuration_core('policy_validate', body['policy'])['policy']
    # Match ownership transfers' workspace -> department lock order. Inserting a
    # defaults row also checks its workspace FK, so taking the department first
    # could deadlock against a concurrent move of a previously unconfigured workspace.
    conn.execute('SELECT w.workspace_id FROM cc_workspaces w JOIN cc_workspace_departments m ON m.workspace_id=w.workspace_id WHERE m.org_id=%s AND m.department_id=%s ORDER BY w.workspace_id FOR UPDATE OF w', (org, department)).fetchall()
    conn.execute('SELECT department_id FROM cc_departments WHERE org_id=%s AND department_id=%s FOR UPDATE', (org, department))
    old = policy(conn, org, department)
    if old is None:
        return None
    if old['policy_version'] != body['expected_version']:
        raise _Conflict('department_policy_version_conflict')
    conn.execute('UPDATE cc_departments SET policy=%s::jsonb,policy_version=policy_version+1,updated_by_policy=%s WHERE department_id=%s', (json.dumps(value), actor, department))
    # SDKs already report workspace configuration versions; invalidate that generation
    # as well so a retrieved older department policy is shown as stale.
    conn.execute('INSERT INTO cc_application_defaults(workspace_id,version,config) SELECT workspace_id,1,\'{}\'::jsonb FROM cc_workspace_departments WHERE department_id=%s ORDER BY workspace_id ON CONFLICT(workspace_id) DO UPDATE SET version=cc_application_defaults.version+1', (department,))
    catalog_store._bump(conn)
    ws.withdraw(conn)
    return policy(conn, org, department)


def assign(conn, org, workspace, department, actor, *, expected_version=None, expected_policy_version=None):
    if not isinstance(department, str):
        raise ws.WorkspaceWriteError('department_required')
    found = conn.execute('SELECT workspace_id FROM cc_workspaces WHERE workspace_id=%s AND org_id=%s FOR UPDATE', (workspace, org)).fetchone()
    target = conn.execute("SELECT department_id FROM cc_departments WHERE department_id=%s AND org_id=%s AND status='active' FOR UPDATE", (department, org)).fetchone()
    if not found or not target:
        raise ws.WorkspaceWriteError('workspace_or_department_not_found')
    if expected_policy_version is not None and (type(expected_policy_version) is not int or policy(conn, org, department)['policy_version'] != expected_policy_version):
        raise _Conflict('department_policy_version_conflict')
    old = mapping(conn, workspace)
    if expected_version is not None and (type(expected_version) is not int or old is None or old['department_version'] != expected_version):
        raise _Conflict('department_mapping_version_conflict')
    conn.execute('INSERT INTO cc_workspace_departments(workspace_id,org_id,department_id,updated_by) VALUES (%s,%s,%s,%s) ON CONFLICT(workspace_id) DO UPDATE SET department_id=excluded.department_id,version=cc_workspace_departments.version+1,updated_by=excluded.updated_by,updated_at=NOW()', (workspace, org, department, actor))
    if old and old['department_id'] != department:
        conn.execute('INSERT INTO cc_application_defaults(workspace_id,version,config) VALUES (%s,1,\'{}\'::jsonb) ON CONFLICT(workspace_id) DO UPDATE SET version=cc_application_defaults.version+1', (workspace,))
    catalog_store._bump(conn)
    ws.withdraw(conn)
    return mapping(conn, workspace)


def bootstrap_workspace(conn, org, body, actor):
    if org != catalog.ORG_DEFAULT:
        raise ws.WorkspaceWriteError('organization_provisioning_not_available')
    if not isinstance(body, dict) or set(body) - {'name', 'description', 'department_id', 'request_id'}:
        raise ws.WorkspaceWriteError('invalid_onboarding_fields')
    request = body.get('request_id')
    if not isinstance(request, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', request):
        raise ws.WorkspaceWriteError('onboarding_request_id_required')
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', ('onboarding:' + org + ':' + request,))
    previous = conn.execute('SELECT payload_hash,workspace_id FROM cc_onboarding_requests WHERE org_id=%s AND request_id=%s', (org, request)).fetchone()
    if previous:
        if previous[0] != digest:
            raise _Conflict('onboarding_request_conflict')
        return {'workspace_id': previous[1], **mapping(conn, previous[1]), 'replayed': True}
    name = ws._name(body.get('name'))
    description = ws._description(body.get('description'))
    department = body.get('department_id') or default_department(conn, org)
    if not conn.execute("SELECT 1 FROM cc_departments WHERE org_id=%s AND department_id=%s AND status='active'", (org, department)).fetchone():
        raise ws.WorkspaceWriteError('department_not_found')
    # All resource creation, explicit admin membership/grants and ownership are one transaction.
    cid = catalog_store.create_catalog(conn, name[:104] + ' ' + secrets.token_hex(4), actor, org)
    namespace = catalog_store.create_namespace(conn, cid, 'Runs', actor)
    wid = ws.create_workspace(conn, name, description, [{'catalog': cid, 'access': 'read_write'}], namespace, [], [actor], True, actor)
    assign(conn, org, wid, department, actor)
    conn.execute('INSERT INTO cc_onboarding_requests(org_id,request_id,payload_hash,workspace_id) VALUES (%s,%s,%s,%s)', (org, request, digest, wid))
    return {'workspace_id': wid, 'catalog_id': cid, 'runs_namespace_id': namespace, **mapping(conn, wid), 'replayed': False}
