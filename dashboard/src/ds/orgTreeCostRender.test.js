// The Cost and Monitor tabs of the Organization page (react-dom/server over an esbuild bundle): Cost per level (organization with its
// departments, department with its workspaces, workspace with its budget editor and models), Monitor's "Open full page" link, and the
// "Looking at" chip of a full page opened from a node.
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

test('render: Cost tab at each level, Monitor tab link, Looking at chip', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-orgtree-cost-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { CostPanel } from ${P('components', 'ds', 'OrgTreeBudget.jsx')}
import { MonitorPanel } from ${P('components', 'ds', 'OrgTreeTabPanel.jsx')}
import LookingFromTree from ${P('components', 'ds', 'LookingFromTree.jsx')}
const R = (el, at = '/') => renderToStaticMarkup(<MemoryRouter initialEntries={[at]}>{el}</MemoryRouter>)
const st = (level, word) => ({ level, word })
const opt = [{ value: 'warn', label: 'Warn only' }, { value: 'block', label: 'Block requests' }]
const models = { rows: [{ model: 'sonnet', requests: 5, cost_usd: 90 }], total: 12, note: 'Model figures of 1 aggregate-only workspace are withheld.' }
const derived = { limit_usd: 150, spent_usd: 90, budgeted: 2, unbudgeted: 0, status: st('ok', 'Budget: within limit') }
const setting = { editable: false, why: 'Derived from the workspaces below.' }
const org = { id: 'org_default', name: 'Acme', kind: 'org' }
const dep = { id: 'dep_fin', name: 'Finance', kind: 'department' }
const ws = { id: 'f1', name: 'Fin One', kind: 'workspace' }
const costOrg = { key: 'cost', level: 'org', options: { enforce: opt }, settings: [setting], derived, models, links: [{ label: 'Open full page: Cost and budgets', to: '/account/cost?looking=org' }],
  departments: [{ id: 'dep_fin', name: 'Finance', workspaces: 2, limit_usd: 150, spent_usd: 90, status: st('ok', 'Budget: within limit') }], children: [{ id: 'f1', name: 'Fin One', limit_usd: 100, spent_usd: 90, status: st('ok', 'Budget: within limit') }], children_total: 1 }
const costDep = { ...costOrg, level: 'department', departments: undefined }
const costWs = { key: 'cost', level: 'workspace', options: { enforce: opt }, settings: [{ key: 'budget.limit', value: 100, here: 'set_here', editable: true, why: '' }], models: { rows: [], total: 0, note: null },
  current: { id: 'f1', limit_usd: 100, warn_pct: 80, enforce: 'warn', spent_usd: 40, headroom_usd: 60, status: st('ok', 'Budget: within limit') }, links: [{ label: 'Open full page: Cost for this workspace', to: '/account/cost/w/f1?looking=workspace' }] }
const out = {
  org: R(<CostPanel data={costOrg} node={org} onChanged={() => {}} />),
  dep: R(<CostPanel data={costDep} node={dep} onChanged={() => {}} />),
  ws: R(<CostPanel data={costWs} node={ws} onChanged={() => {}} />),
  mon: R(<MonitorPanel data={{ key: 'monitor', level: 'department', links: [{ label: 'Open full page: Department control tower', to: '/account/departments/dep_fin/monitor?looking=department' }] }} node={dep} />),
  chip: R(<LookingFromTree />, '/account/cost?looking=department'),
  noChip: R(<LookingFromTree />, '/account/cost'),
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

    // organization: the departments underneath, the derived sum, models, the full-page link; no budget editor above a workspace
    assert.ok(h.org.includes('data-testid="org-cost-departments"') && text(h.org).includes('Finance') && text(h.org).includes('Spent this month'))
    assert.ok(text(h.org).includes('Derived from the workspaces below') && !h.org.includes('org-budget-limit') && !h.org.includes('<select'))
    assert.ok(text(h.org).includes('sonnet') && text(h.org).includes('Showing 1 of 12 models') && text(h.org).includes('withheld'))
    assert.ok(h.org.includes('href="/account/cost?looking=org"'))
    // department: its workspaces listed, no departments table
    assert.ok(!h.dep.includes('org-cost-departments') && text(h.dep).includes('Fin One') && !h.dep.includes('org-budget-limit'))
    // workspace: the budget editor (the former Budget tab) is inside Cost
    assert.ok(h.ws.includes('data-testid="org-budget-limit"') && h.ws.includes('>Block requests<') && text(h.ws).includes('$60.00'))
    assert.ok(text(h.ws).includes('No model spend recorded this month') && h.ws.includes('href="/account/cost/w/f1?looking=workspace"'))
    // monitor: the full-page link carries the level
    assert.ok(h.mon.includes('data-testid="org-tab-monitor"') && h.mon.includes('href="/account/departments/dep_fin/monitor?looking=department"'))
    // the chip
    assert.ok(text(h.chip).includes('Looking at: Department') && h.chip.includes('href="/account/organization"'))
    assert.equal(h.noChip, '')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
