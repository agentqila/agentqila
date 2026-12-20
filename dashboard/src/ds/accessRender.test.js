// Render test of the Users page parts: the effective-access view, the credentials table (never a secret), the role matrix, and
// the role / deactivate controls (disabled with a reason for the last active admin, "Managed by IdP" read-only).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Users parts: access view, credentials, matrix, controls', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-access-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { AccessDetail, RolesMatrix } from ${P('pages', 'account', 'AccessParts.jsx')}
import { RoleCell, ActiveCell } from ${P('pages', 'account', 'Users.jsx')}
import { mergePeople } from ${P('ds', 'accessView.js')}
const defs = [{ id: 'config', kind: 'dashboard', summary: 'Change settings' }, { id: 'node.read', kind: 'namespace', summary: 'Read a namespace' }]
const access = { user: 'ann', name: 'Ann A', kind: 'user', status: 'active', mode: 'shared',
  org_role: { role: 'viewer', source: 'group:finance', managed: true }, groups: [{ id: 'g1', name: 'finance' }],
  nodes: [{ kind: 'namespace', id: 'n1', name: 'Sales', parent: 'c1', role: 'operator', source: 'manual', via: [{ role: 'operator', source: 'manual' }, { role: 'admin', source: 'group:finance' }], actions: ['node.read'], capped: true }],
  credentials: [{ kind: 'api_key', id: 'k1', label: 'ci key', owner: 'ann', scope: 'ws_a', expires_at: null, last_used_at: null, status: 'active', secret: 'sk-SECRETVALUE' },
    { kind: 'workspace_token', id: 't1', label: 'laptop', owner: 'ann', scope: 'ws_a', expires_at: '2026-10-01T00:00:00Z', last_used_at: '2026-09-30T00:00:00Z', status: 'expired' }] }
const matrix = { roles: [{ role: 'admin', ceiling: 'all', permissions: ['config', 'node.read'] }, { role: 'viewer', ceiling: 'read', permissions: ['node.read'] }],
  actions: defs, delegated_roles: ['operator'], delegated_actions: [{ id: 'node.read', roles: ['operator'], write: false, summary: 'Read in scope' }] }
const people = mergePeople([{ username: 'ann', role: 'admin', active: true }, { username: 'bob', role: 'viewer', active: true }], [{ id: 'sso1', display_name: 'Sam', kind: 'user', status: 'active' }])
const roles = ['admin', 'operator', 'viewer', 'custodian']
const noop = () => {}
console.log('@@' + JSON.stringify({
  access: renderToString(<AccessDetail access={access} defs={defs} now={Date.parse('2026-11-18T00:00:00Z')} />),
  matrix: renderToString(<RolesMatrix data={matrix} />),
  lastAdmin: renderToString(<><RoleCell person={people[0]} people={people} roles={roles} onRole={noop} /><ActiveCell person={people[0]} people={people} onActive={noop} /></>),
  other: renderToString(<><RoleCell person={people[1]} people={people} roles={roles} onRole={noop} /><ActiveCell person={people[1]} people={people} onActive={noop} /></>),
  managed: renderToString(<RoleCell person={{ ...people[1], managed: true }} people={people} roles={roles} onRole={noop} />),
  sso: renderToString(<RoleCell person={people[2]} people={people} roles={roles} onRole={noop} />),
}))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    // effective access: org role + source + managed pill, node row with source and capped note, grouped actions
    assert.ok(h.access.includes('data-testid="managed-pill"') && h.access.includes('group:finance') && h.access.includes('viewer'))
    assert.ok(h.access.includes('Sales') && h.access.includes('assigned directly') && h.access.includes('data-testid="capped-note"'))
    assert.ok(h.access.includes('Namespace<!-- -->: ') && h.access.includes('node.read'))
    // credentials: kind label, label, owner, scope, expiry, last used, status; never the secret
    assert.ok(h.access.includes('API key') && h.access.includes('ci key') && h.access.includes('Never used') && h.access.includes('Never'))
    assert.ok(h.access.includes('Expired 2026-10-01') && h.access.includes('Workspace token') && h.access.includes('data-status="expired"'))
    assert.ok(!h.access.includes('SECRETVALUE'))
    // matrix: a column per role, grouped actions, summaries, a held mark per cell, the delegated section
    assert.ok(h.matrix.includes('>admin<') && h.matrix.includes('>viewer<') && h.matrix.includes('roles-group-dashboard') && h.matrix.includes('roles-group-namespace'))
    assert.ok(h.matrix.includes('Change settings') && h.matrix.includes('data-held="yes"') && h.matrix.includes('data-held="no"') && h.matrix.includes('roles-delegated'))
    // controls: the last active admin is disabled with a reason; others are enabled; managed is read-only; SSO has no select
    assert.match(h.lastAdmin, /<select[^>]*disabled=""/); assert.ok(h.lastAdmin.includes('last active admin') && /disabled=""[^>]*data-testid="active-ann"/.test(h.lastAdmin))
    assert.ok(!/<select[^>]*disabled=""/.test(h.other) && h.other.includes('>Deactivate<') && !h.other.includes('last active admin'))
    assert.ok(h.managed.includes('Managed by IdP') && !h.managed.includes('<select'))
    assert.ok(!h.sso.includes('<select') && h.sso.includes('from IdP group'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
