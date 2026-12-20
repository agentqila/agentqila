import test from 'node:test'
import assert from 'node:assert/strict'
import { UNASSIGNED, budgetState, compareChildren, dailySeries, gateAdmin, grantsSummary, grantsText, levelAttention, runSplit } from './levelHome.js'

const kids = [{ id: 'ns_a', name: 'Alpha', kind: 'namespace' }, { id: 'ns_b', name: 'Beta', kind: 'namespace' }, { id: UNASSIGNED, name: 'Unassigned', kind: 'namespace' }]
const sums = { ns_a: { assets: 2, runs: 5, month_usd: 30 }, ns_b: { assets: 0, runs: 1, month_usd: 10 }, [UNASSIGNED]: { assets: 0, runs: 4, month_usd: 5 } }
const paths = { permissions: '/catalog/ns_a/permissions', assets: '/catalog/ns_a/assets', budgets: '/admin/budgets', assign: '/admin/namespaces', child: id => `/catalog/${id}` }

test('levelHome: budget state needs a budget and a spend figure', () => {
  assert.deepEqual(budgetState(5, null), { status: 'none', pct: null })
  assert.deepEqual(budgetState(null, 10), { status: 'none', pct: null })
  assert.deepEqual(budgetState(7, 10), { status: 'ok', pct: 70 })
  assert.equal(budgetState(8, 10).status, 'near')
  assert.equal(budgetState(10, 10).status, 'over')
  assert.equal(budgetState(1, 0).status, 'none')
})

test('levelHome: children are compared by spend with shares of the listed total; missing sums stay null', () => {
  const rows = compareChildren(kids, sums, { ns_a: 32 })
  assert.deepEqual(rows.map(r => r.id), ['ns_a', 'ns_b', UNASSIGNED])
  assert.equal(rows[0].share, 67); assert.equal(rows[1].share, 22)
  assert.equal(rows[0].budget.status, 'near'); assert.equal(rows[1].budget.status, 'none')
  const none = compareChildren(kids, null, null)
  assert.ok(none.every(r => r.month_usd === null && r.share === null && r.runs === null))
  assert.deepEqual(compareChildren(null, sums, null), [])
})

test('levelHome: run split reads the unassigned bucket, and is null without one', () => {
  assert.deepEqual(runSplit(compareChildren(kids, sums, null)), { assigned: 6, unassigned: 4, unassigned_usd: 5 })
  assert.equal(runSplit(compareChildren(kids.slice(0, 2), sums, null)), null)
})

test('levelHome: daily series keeps numbers only; grants summary counts direct and inherited', () => {
  assert.deepEqual(dailySeries([{ day: 'd', usd: 1 }, { usd: 'x' }, null, { usd: 0 }]), [1, 0])
  assert.deepEqual(dailySeries(undefined), [])
  const g = grantsSummary([{ principal: 'a', privilege: 'read' }, { principal: 'a', privilege: 'manage', inherited: true }, { principal: 'b', privilege: 'read' }])
  assert.deepEqual(g, { total: 3, direct: 2, inherited: 1, principals: 2, by: { read: 2 } })
  assert.equal(grantsText(g), '2 principals · 2 direct, 1 inherited (2 read)')
  assert.equal(grantsSummary(null), null); assert.equal(grantsText(null), '')
})

test('levelHome attention: a catalog flags budgets, concentration, unassigned runs and unbudgeted spend', () => {
  const rows = compareChildren(kids, sums, { ns_a: 32, ns_b: 5 })
  const items = levelAttention({ kind: 'catalog', node: { id: 'cat_x', name: 'Main' }, rows, schemaRows: rows, split: runSplit(rows), paths })
  const ids = items.map(i => i.id)
  assert.ok(ids.includes('near-ns_a') && ids.includes('over-ns_b') && ids.includes('unassigned-runs'))
  assert.ok(ids.includes('concentrated-ns_a'), 'Alpha is 67% of the listed spend')
  assert.equal(items.find(i => i.id === 'over-ns_b').severity, 'high')
  assert.equal(items.find(i => i.id === 'unassigned-runs').action.to, '/admin/namespaces')
  assert.ok(items.every(i => i.action && i.action.label))
  assert.deepEqual(levelAttention({ kind: 'catalog', node: { id: 'cat_x', name: 'Main' }, rows: [], schemaRows: [], paths }), [])
})

test('levelHome attention: a schema reports its own budget, unassigned bucket, emptiness and missing grants', () => {
  const node = { id: 'ns_a', name: 'Alpha' }
  const over = levelAttention({ kind: 'namespace', node, summary: { month_usd: 12, budget_usd: 10, assets: { tool: 1 } }, paths })
  assert.equal(over[0].id, 'over-ns_a')
  const nob = levelAttention({ kind: 'namespace', node, summary: { month_usd: 3, budget_usd: null, assets: {} }, paths })
  assert.deepEqual(nob.map(i => i.id), ['nobudget-ns_a', 'empty-ns_a'])
  const un = levelAttention({ kind: 'namespace', node: { id: UNASSIGNED, name: 'Unassigned' }, summary: { runs: 3, month_usd: 2, assets: {} }, paths })
  assert.deepEqual(un.map(i => i.id), ['unassigned-runs'])
  const grants = levelAttention({ kind: 'namespace', node, summary: { month_usd: 0, assets: { tool: 1 } }, grants: { total: 0 }, canManage: true, paths })
  assert.deepEqual(grants.map(i => i.id), ['no-grants'])
  assert.deepEqual(levelAttention({ kind: 'namespace', node, summary: { month_usd: 0, assets: { tool: 1 } }, grants: { total: 0 }, canManage: false, paths }), [], 'grants are only judged for a manager')
  assert.deepEqual(levelAttention({}), [])
})

test('levelHome: admin-only actions are disabled for a non-admin with a reason', () => {
  const items = [{ id: 'a', action: { label: 'x', to: '/admin/budgets' } }, { id: 'b', action: { label: 'y', to: '/catalog/ns_a' } }]
  const g = gateAdmin(items, false)
  assert.equal(g[0].allowed, false); assert.ok(g[0].denyReason); assert.equal(g[1].allowed, undefined)
  assert.equal(gateAdmin(items, true)[0].allowed, undefined)
  assert.deepEqual(gateAdmin(null, true), [])
})

import { guardView } from './levelHome.js'
const R1 = '00000000-0000-4000-8000-000000000001'
const R2 = '00000000-0000-4000-8000-000000000002'

test('levelHome: guardView shows the server counts and links each to its run ids; nothing served is null', () => {
  assert.equal(guardView(null), null)
  assert.equal(guardView({ warnings: 1 }), null)
  const v = guardView({ days: 7, warnings: 3, blocks: 2, runs: 2, run_ids: [R1, R2, 'x'], by_rule: [
    { kind: 'session_usd', action: 'warn', count: 3, runs: 2, run_ids: [R1, R2] }, { kind: 'loop', action: 'block', count: 2, runs: 1, run_ids: [R2] }] })
  assert.equal(v.warnings, 3); assert.equal(v.blocks, 2); assert.equal(v.runs, 2)
  assert.equal(v.url, `/runs?window=7d&ids=${R1},${R2}`)
  assert.deepEqual(v.rules.map(r => [r.kind, r.severity, r.count, r.url]), [['session_usd', 'Warning', 3, `/runs?window=7d&ids=${R1},${R2}`], ['loop', 'Block', 2, `/runs?window=7d&ids=${R2}`]])
  assert.equal(guardView({ warnings: 0, blocks: 0, runs: 0, run_ids: [], by_rule: [] }).url, null)
})
