// Render test of the custom-roles parts (access plan, phase C): the role builder with content actions disabled and
// their reason, the list with assignment counts and the namespace-admin template row, the assignments table.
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

test('Custom roles parts: builder, list with counts and template, assignments', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-croles-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { RoleBuilder, CustomRolesList, AssignmentsTable } from ${P('pages', 'account', 'CustomRoles.jsx')}
const catalog = { levels: ['org', 'department', 'workspace', 'namespace'], actions: [
  { id: 'read', summary: 'See metrics', level: 'workspace', eligible: true },
  { id: 'audit', summary: 'Read the audit trail', level: 'org', eligible: true },
  { id: 'content', summary: 'Read stored prompt text', level: 'org', eligible: false, reason: 'content_action' },
  { id: 'run.debug.list', summary: 'List held requests', level: 'namespace', eligible: true }] }
const noop = () => {}
const draft = { id: '', name: 'Security reviewer', description: '', level: 'workspace', actions: ['read'] }
const roles = [{ id: 'crole_1', name: 'Reviewer', description: 'Reads audit', level: 'org', actions: ['audit'], assignments: 2 },
  { id: 'crole_2', name: 'Debugger', level: 'namespace', actions: ['run.debug.list'], assignments: 0 }]
const builtin = [{ id: 'admin', name: 'Admin', level: 'org', assignable: false }, { id: 'namespace_admin', name: 'Namespace admin', level: 'namespace', assignable: true, summary: 'Manages a namespace' }]
const rows = [{ id: 'asg_1', role_id: 'crole_1', role_name: 'Reviewer', principal_id: 'grp_a', principal_name: 'Analysts', principal_kind: 'group', node_kind: 'org', node_id: 'org_default', node_name: 'Acme', assigned_by: 'root', assigned_at: '2026-11-18T10:00:00Z' }]
console.log('@@' + JSON.stringify({
  builder: renderToString(<RoleBuilder catalog={catalog} draft={draft} onChange={noop} onSave={noop} onCancel={noop} />),
  empty: renderToString(<RoleBuilder catalog={catalog} draft={{ ...draft, name: '', actions: [] }} onChange={noop} onSave={noop} onCancel={noop} error="Another custom role already has that name" />),
  list: renderToString(<CustomRolesList roles={roles} builtin={builtin} onEdit={noop} onDelete={noop} onAssign={noop} />),
  none: renderToString(<CustomRolesList roles={[]} builtin={builtin} onEdit={noop} onDelete={noop} onAssign={noop} />),
  table: renderToString(<AssignmentsTable rows={rows} onRemove={noop} />),
  tableEmpty: renderToString(<AssignmentsTable rows={[]} onRemove={noop} />),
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
    // builder: the level is a select; the content action is a disabled checkbox with its reason; above-level ones are disabled
    assert.ok(/<select[^>]*data-testid="role-level"/.test(h.builder) && h.builder.includes('Workspace'))
    assert.ok(/<input[^>]*disabled=""[^>]*data-testid="action-content"/.test(h.builder) || /data-testid="action-content"[^>]*disabled=""/.test(h.builder))
    assert.ok(h.builder.includes('Stored content is never part of a custom role'))
    assert.ok(/data-testid="action-audit"[^>]*disabled=""|disabled=""[^>]*data-testid="action-audit"/.test(h.builder), 'org-level action above a workspace role')
    assert.ok(!/disabled=""[^>]*data-testid="action-read"/.test(h.builder) && /checked=""[^>]*data-testid="action-read"|data-testid="action-read"[^>]*checked=""/.test(h.builder))
    assert.ok(h.builder.includes('Create role') && !h.builder.includes('data-testid="role-problem"'))
    // a draft with no name or action cannot be saved and says why; a server error is shown
    assert.ok(/disabled=""[^>]*data-testid="role-save"|data-testid="role-save"[^>]*disabled=""/.test(h.empty) && h.empty.includes('Give the role a name'))
    assert.ok(h.empty.includes('Another custom role already has that name'))
    // list: counts, delete off while assigned (with the reason), the template row
    assert.ok(h.list.includes('Assigned 2 times') && h.list.includes('Not assigned'))
    assert.ok(/data-testid="delete-crole_1"[^>]*disabled=""|disabled=""[^>]*data-testid="delete-crole_1"/.test(h.list) && h.list.includes('still assigned'))
    assert.ok(!/data-testid="delete-crole_2"[^>]*disabled=""|disabled=""[^>]*data-testid="delete-crole_2"/.test(h.list))
    assert.ok(h.list.includes('data-testid="builtin-namespace_admin"') && h.list.includes('Built-in template') && !h.list.includes('builtin-admin'))
    assert.ok(h.none.includes('custom-roles-empty') && h.none.includes('builtin-namespace_admin'))
    // assignments
    assert.ok(h.table.includes('Analysts') && h.table.includes('Group') && h.table.includes('Organization: Acme') && h.table.includes('data-testid="remove-asg_1"'))
    assert.ok(h.tableEmpty.includes('assignments-empty'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
