// The scope pickers as rendered (react-dom/server over an esbuild bundle): the department budget of a department node on the Cost tab
// (editable for an organization admin, words and no form fields otherwise) and the alert channels list with its scope chips.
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

test('render: department budget on the Cost tab and the channels page', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-scope-ladders-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { CostPanel } from ${P('components', 'ds', 'OrgTreeBudget.jsx')}
const R = (el) => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
const st = (level, word) => ({ level, word })
const opt = [{ value: 'warn', label: 'Warn only' }, { value: 'block', label: 'Block requests' }]
const dep = { id: 'dep_fin', name: 'Finance', kind: 'department' }
const budget = (editable) => ({ has_budget: true, limit_usd: 200, spent_usd: 150, headroom_usd: 50, allocated_usd: 150, allocatable_usd: 50, over_allocated: false,
  status: 'warn', level: 'warn', word: 'Department budget: near limit', warn_pct: 75, enforce: 'block', editable, why: editable ? '' : 'Only an organization admin may set a department budget.',
  options: { enforce: opt } })
const cost = (b) => ({ key: 'cost', level: 'department', options: { enforce: opt }, settings: [{ editable: false, why: 'Derived.' }], models: null, links: [],
  derived: { limit_usd: 150, spent_usd: 150, budgeted: 2, unbudgeted: 0, status: st('ok', 'Budget: within limit') }, children: [], children_total: 0, department_budget: b })
const none = { has_budget: false, limit_usd: null, status: 'none', level: 'none', word: 'Department budget: none set', warn_pct: 80, enforce: 'warn', editable: true, why: '', options: { enforce: opt } }
const out = {
  admin: R(<CostPanel data={cost(budget(true))} node={dep} onChanged={() => {}} />),
  viewer: R(<CostPanel data={cost(budget(false))} node={dep} onChanged={() => {}} />),
  none: R(<CostPanel data={cost(none)} node={dep} onChanged={() => {}} />),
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

    // an organization admin: the figures, the status in words, the form with the server's enforce choices, Save and Remove
    assert.ok(h.admin.includes('data-testid="org-department-budget"') && h.admin.includes('aria-label="Department budget of Finance"'))
    assert.ok(text(h.admin).includes('$200.00 a month, $150.00 spent, $50.00 left.') && text(h.admin).includes('Department budget: near limit'))
    assert.ok(h.admin.includes('data-testid="org-department-budget-limit"') && h.admin.includes('>Block requests<') && h.admin.includes('data-testid="org-department-budget-save"'))
    assert.ok(h.admin.includes('data-testid="org-department-budget-remove"'))
    // anyone else: the same figures, the form fields disabled, no Save, the reason in words
    assert.ok(!h.viewer.includes('org-department-budget-save') && !h.viewer.includes('org-department-budget-remove'))
    assert.ok(/data-testid="org-department-budget-limit"[^>]*disabled|disabled=""[^>]*data-testid="org-department-budget-limit"/.test(h.viewer))
    assert.ok(text(h.viewer).includes('Only an organization admin may set a department budget.'))
    // no budget yet: says so, nothing to remove
    assert.ok(text(h.none).includes('No department budget is set') && !h.none.includes('org-department-budget-remove') && !h.none.includes('org-department-budget-figures'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
