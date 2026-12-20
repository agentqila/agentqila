// The settings tabs of the Organization page (react-dom/server over an esbuild bundle): what the server's answer draws, which
// controls exist only when `editable`, and that every fixed-set field is a dropdown (never free text).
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

test('render: members, budget, features, connectors and compliance panels', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-orgtree-set-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { MembersPanel, FeaturesPanel } from ${P('components', 'ds', 'OrgTreeSettings.jsx')}
import { BudgetPanel, OrgLevelPanel } from ${P('components', 'ds', 'OrgTreeBudget.jsx')}
const R = el => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
const ws = { id: 'ws_1', name: 'Fin One', kind: 'workspace' }
const dep = { id: 'dep_fin', name: 'Finance', kind: 'department' }
const src = (level, id, name) => ({ level, node_id: id, name })
const members = { options: { roles: [{ value: 'user', label: 'Member' }, { value: 'admin', label: 'Workspace admin' }] }, editable: true, total: 3, rows: [
  { person: 'ann', display: 'Ann', role: 'user', role_label: 'Member', level: 'Workspace', source: src('workspace', 'ws_1', 'Fin One'), here: 'set_here', editable: true, why: '' },
  { person: 'bob', display: 'Bob', role: 'department_admin', role_label: 'Department admin', level: 'Department', source: src('department', 'dep_fin', 'Finance'), here: 'inherited', editable: false, why: 'Granted at Department: change it there.' }] }
const opt = [{ value: 'warn', label: 'Warn only' }, { value: 'block', label: 'Block requests' }]
const budgetWs = { key: 'budget', editable: true, options: { enforce: opt }, settings: [{ key: 'budget.limit', value: 100, here: 'set_here', editable: true, why: '', source: src('workspace', 'ws_1', 'Fin One') }],
  current: { id: 'ws_1', limit_usd: 100, warn_pct: 80, enforce: 'warn', spent_usd: 40, headroom_usd: 60, status: { level: 'ok', word: 'Budget: within limit' } }, write: { put: '/api/account/budgets/ws_1' } }
const budgetDep = { key: 'budget', options: { enforce: opt }, settings: [{ key: 'budget.limit', value: 150, here: 'not_overridable', editable: false, why: 'Derived from the workspaces below.', source: src('department', 'dep_fin', 'Finance') }],
  derived: { limit_usd: 150, spent_usd: 90, budgeted: 2, unbudgeted: 1, status: { level: 'warn', word: 'Budget: near limit' } },
  children: [{ id: 'f1', name: 'Fin One', limit_usd: 100, spent_usd: 90, status: { level: 'warn', word: 'Budget: near limit' } }, { id: 'f2', name: 'Fin Two', limit_usd: null, spent_usd: 0, status: { level: 'none', word: 'Budget: none set' } }], children_total: 3 }
const feat = (extra) => ({ key: 'x', label: 'Cost guard', category: 'FinOps', value: 'on', here: 'inherited', source: src('instance', '', 'this install'), editable: true, why: '', ...extra })
const features = { editable: true, department_rung: true, options: { state: [{ value: 'on', label: 'On' }, { value: 'off', label: 'Off' }] }, scope: { level: 'workspace', id: 'ws_1' }, rows: [
  feat({ key: 'a', label: 'Cost guard' }), feat({ key: 'b', label: 'Judges', value: 'off', here: 'not_overridable', editable: false, source: src('org', 'org_default', 'Acme'), why: 'Switched off at organization; a lower level cannot switch it back on.' }),
  feat({ key: 'c', label: 'Traces', value: 'off', here: 'overridden', source: src('workspace', 'ws_1', 'Fin One') })] }
const conn = { rows: [{ id: 'c1', name: 'Warehouse', value: 'in force', here: 'not_overridable', source: src('org', 'org_default', 'Acme'), mapped_here: [{ id: 'ns_a', name: 'Sales' }], why: 'Not overridable here: connectors are set for the whole organization.' }], why: 'Not overridable here: connectors are an organization-level setting.', links: [{ label: 'Open Data connectors', to: '/account/connectors' }] }
const out = {
  members: R(<MembersPanel data={members} node={ws} onChanged={() => {}} />),
  membersEmpty: R(<MembersPanel data={{ rows: [], options: {} }} node={ws} onChanged={() => {}} />),
  membersRo: R(<MembersPanel data={{ ...members, editable: false, why: 'You may look at this workspace, not change it.', rows: members.rows.map(r => ({ ...r, editable: false })) }} node={ws} onChanged={() => {}} />),
  budgetWs: R(<BudgetPanel data={budgetWs} node={ws} onChanged={() => {}} />),
  budgetDep: R(<BudgetPanel data={budgetDep} node={dep} onChanged={() => {}} />),
  features: R(<FeaturesPanel data={features} node={ws} onChanged={() => {}} />),
  featuresDeptOff: R(<FeaturesPanel data={{ ...features, department_rung: false, rows: [feat({ editable: false, why: 'Per-department switches arrive with the department rung.' })] }} node={dep} onChanged={() => {}} />),
  conn: R(<OrgLevelPanel data={conn} node={ws} noun="connectors" />),
  connEmpty: R(<OrgLevelPanel data={{ rows: [], links: [] }} node={ws} noun="connectors" />),
}
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.sessionStorage = global.localStorage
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
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()
    const count = (html, re) => (html.match(re) || []).length

    // members: the role is a dropdown from the server's options, only for a row granted here; others are words with the reason
    assert.ok(h.members.includes('data-testid="org-member-role-ann"') && h.members.includes('>Workspace admin<'))
    assert.ok(!h.members.includes('org-member-role-bob'), 'a role granted above has no control')
    assert.ok(text(h.members).includes('Granted at Department: change it there.') && text(h.members).includes('Inherited (Finance)'))
    assert.ok(h.members.includes('data-testid="org-member-level-ann"') && text(h.members).includes('Level'))
    assert.ok(h.membersEmpty.includes('org-members-empty'))
    assert.ok(!h.membersRo.includes('<select') && text(h.membersRo).includes('You may look at this workspace, not change it.'))
    assert.equal(count(h.members, /<input/g), 0, 'no free-text field for a role')

    // budget
    assert.ok(h.budgetWs.includes('data-testid="org-budget-limit"') && h.budgetWs.includes('<select') && h.budgetWs.includes('>Block requests<'), 'enforce is a dropdown')
    assert.ok(text(h.budgetWs).includes('$60.00') && text(h.budgetWs).includes('Budget: within limit'))
    assert.ok(!h.budgetDep.includes('data-testid="org-budget-limit"') && !h.budgetDep.includes('<select'), 'a derived budget has no control')
    assert.ok(text(h.budgetDep).includes('Derived from the workspaces below') && text(h.budgetDep).includes('$150') && text(h.budgetDep).includes('1 without a budget'))
    assert.ok(text(h.budgetDep).includes('Fin Two') && text(h.budgetDep).includes('Budget: none set'))

    // features
    assert.equal(count(h.features, /data-testid="org-feature-select-/g), 2, 'inherited-on and overridden rows can be changed; the org-forced one cannot')
    assert.ok(!h.features.includes('org-feature-select-b'))
    assert.ok(text(h.features).includes('Not overridable here (Acme)') && text(h.features).includes('Overridden here') && text(h.features).includes('a lower level cannot switch it back on'))
    assert.ok(!h.featuresDeptOff.includes('<select') && text(h.featuresDeptOff).includes('department rung'))

    // connectors / compliance
    assert.ok(text(h.conn).includes('Warehouse') && text(h.conn).includes('Sales') && text(h.conn).includes('Not overridable here'))
    assert.ok(!h.conn.includes('<select') && !h.conn.includes('<input') && h.conn.includes('/account/connectors'))
    assert.ok(h.connEmpty.includes('org-level-empty'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
