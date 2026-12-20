// The Organization tree's navigation helpers (ds/orgTreeNav.js): row figures, remembered expansion, Expand all, the + Add actions, the
// Setup step in the URL. The server decides every number and which child may be added; these only shape what it gave.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  addAction, expandAllIds, loadExpanded, needsChildren, pickStep, rowFigures, saveExpanded, setupLeafTarget, stepOf, withStep,
} from './orgTreeNav.js'

const memory = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v) } }

test('a workspace row shows runs 24h, spend and open alerts, each with its unit', () => {
  const f = rowFigures({ kind: 'workspace', badges: { runs_24h: 12, spend_usd: 3.4, issues: 2 } })
  assert.deepEqual(f.map(x => x.text), ['12 runs 24h', '$3.40', '2 open'])
  assert.equal(f[2].warn, true)
  assert.deepEqual(rowFigures({ kind: 'workspace', badges: { runs_24h: 0, spend_usd: 0, issues: 0 } }).map(x => x.text), ['0 runs 24h', '$0.00'])
  assert.deepEqual(rowFigures({ kind: 'workspace', badges: null }), [])
})

test('agent, group and application rows have their own figures', () => {
  assert.deepEqual(rowFigures({ kind: 'agent', badges: { runs: 4, cost_usd: 1.5, incidents: 0 } }).map(x => x.text), ['4 runs 7d', '$1.50'])
  assert.deepEqual(rowFigures({ kind: 'group', badges: { count: 3 } }).map(x => x.text), ['3'])
  assert.deepEqual(rowFigures({ kind: 'application', badges: { environment: 'prod', client_profile: 'embedded_sdk' } }).map(x => x.text), ['prod', 'embedded_sdk'])
  assert.deepEqual(rowFigures({ kind: 'client', badges: { routed_by: 'admin' } }), [])
})

test('the expansion is remembered, capped, and a blocked store means a fresh tree', () => {
  const s = memory()
  saveExpanded(new Set(['org_default', 'dep_fin']), s)
  assert.deepEqual([...loadExpanded(s)], ['org_default', 'dep_fin'])
  assert.equal(loadExpanded({ getItem: () => { throw new Error('blocked') } }).size, 0)
  assert.equal(loadExpanded({ getItem: () => '{"not":"a list"}' }).size, 0)
  assert.equal(loadExpanded({ getItem: () => JSON.stringify([1, 'a', 'x'.repeat(200)]) }).size, 1)
  assert.doesNotThrow(() => saveExpanded(new Set(['a']), { setItem: () => { throw new Error('blocked') } }))
})

test('Expand all opens organizations, departments and workspaces that have children, not groups', () => {
  const nodes = {
    org: { id: 'org', kind: 'org', has_children: true }, d: { id: 'd', kind: 'department', has_children: true },
    w: { id: 'w', kind: 'workspace', has_children: true }, w0: { id: 'w0', kind: 'workspace', has_children: false },
    g: { id: 'g', kind: 'group', has_children: true }, p: { id: 'p', kind: 'department', has_children: true, breadcrumb: true },
  }
  assert.deepEqual(expandAllIds({ nodes }).sort(), ['d', 'org', 'w'])
})

test('an open node with no loaded children is read once', () => {
  const state = { nodes: { a: { id: 'a', has_children: true }, b: { id: 'b', has_children: true }, c: { id: 'c', has_children: false } }, children: { b: ['x'] } }
  assert.deepEqual(needsChildren(state, new Set(['a', 'b', 'c', 'gone']), new Set()), ['a'])
  assert.deepEqual(needsChildren(state, new Set(['a']), new Set(['a'])), [])
})

test('the + Add items open a page or a tab of the node', () => {
  assert.deepEqual(addAction({ kind: 'department', to: '/account/departments', tab: '' }), { type: 'link', to: '/account/departments' })
  assert.deepEqual(addAction({ kind: 'client', to: '', tab: 'setup' }), { type: 'tab', tab: 'setup', step: 'clients' })
  assert.deepEqual(addAction({ kind: 'application', to: '', tab: 'setup' }), { type: 'tab', tab: 'setup', step: 'applications' })
  assert.equal(addAction({ kind: 'x', to: '', tab: '' }), null)
})

test('a client or application leaf opens the Setup tab of its workspace on its step', () => {
  assert.deepEqual(setupLeafTarget({ kind: 'client', parent_id: 'grp:f1:clients' }), { node: 'f1', tab: 'setup', step: 'clients' })
  assert.deepEqual(setupLeafTarget({ kind: 'application', parent_id: 'grp:f1:applications' }), { node: 'f1', tab: 'setup', step: 'applications' })
  assert.equal(setupLeafTarget({ kind: 'agent', parent_id: 'grp:f1:agents' }), null)
})

test('the step is part of the URL and the first unfinished step is the default', () => {
  assert.equal(withStep('?node=f1&tab=setup', 'agents'), '?node=f1&tab=setup&step=agents')
  assert.equal(withStep('?node=f1&step=agents', ''), '?node=f1')
  assert.equal(stepOf('?step=projects'), 'projects')
  const steps = [{ key: 'clients', done: true }, { key: 'applications', done: false }, { key: 'agents', done: false }]
  assert.equal(pickStep(steps, 'agents'), 'agents')
  assert.equal(pickStep(steps, 'bogus'), 'applications')
  assert.equal(pickStep([{ key: 'a', done: true }], ''), 'a')
  assert.equal(pickStep([], ''), '')
})
