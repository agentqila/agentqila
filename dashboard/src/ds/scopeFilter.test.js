import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { NONE, filterActive, idsFromSearch, keepMatches, levelsQuery, rowEntries, rowOptions, rowSortText, scopeEntries, scopeOptions, scopeSortText, searchWithIds } from './scopeFilter.js'
import { ownerChipView, ownerOptions, ownerSortText, unownedCount, unownedLine } from './ownerChip.js'

const levels = {
  users: {
    ann: { level: 'workspace', workspaces: [{ id: 'w1', name: 'Alpha' }, { id: 'w2', name: 'Beta' }, { id: 'w3', name: 'Gamma' }],
      workspace_chips: { shown: [{ id: 'w1', name: 'Alpha' }, { id: 'w2', name: 'Beta' }], more: 1 },
      departments: [{ id: 'd1', name: 'Finance' }], department_chips: { shown: [{ id: 'd1', name: 'Finance' }], more: 0 } },
    bob: { level: 'personal', workspaces: [], departments: [], workspace_chips: { shown: [], more: 0 }, department_chips: { shown: [], more: 0 } },
  },
  groups: {},
  options: { workspaces: [{ id: 'w1', name: 'Alpha' }], departments: [{ id: 'd1', name: 'Finance' }] },
  matches: ['ann'],
}

test('the URL carries the chosen ids and keeps every other parameter', () => {
  assert.deepEqual(idsFromSearch('?ws=w1,w2,w1&x=1', 'workspace'), ['w1', 'w2'])
  assert.deepEqual(idsFromSearch('', 'department'), [])
  assert.equal(searchWithIds('?table.users.q=ann&ws=w1', 'workspace', []), 'table.users.q=ann')
  assert.equal(searchWithIds('?table.users.q=ann', 'department', ['d1', 'd2']), 'table.users.q=ann&dept=d1%2Cd2')
  assert.equal(levelsQuery({ workspaces: ['w1', NONE], departments: [] }), '?workspace=w1%2C__none__')
  assert.equal(levelsQuery({ workspaces: [], departments: [] }), '')
})

test('a row shows the first two workspaces and the server\'s remainder; every name sorts', () => {
  const e = scopeEntries(levels, 'users', 'ann', 'workspace')
  assert.deepEqual(e.shown.map(x => x.name), ['Alpha', 'Beta'])
  assert.equal(e.more, 1)
  assert.equal(scopeSortText(levels, 'users', 'ann', 'workspace'), 'Alpha, Beta, Gamma')
  assert.deepEqual(scopeEntries(levels, 'users', 'nobody', 'workspace'), { shown: [], more: 0, all: [] })
  assert.deepEqual(scopeEntries(null, 'users', 'ann', 'workspace'), { shown: [], more: 0, all: [] })
})

test('the options are the server\'s, with a "none" choice; the filter keeps what the server matched', () => {
  assert.deepEqual(scopeOptions(levels, 'workspace'), [{ value: NONE, label: 'No workspace' }, { value: 'w1', label: 'Alpha' }])
  assert.deepEqual(scopeOptions(null, 'department'), [{ value: NONE, label: 'No department' }])
  const rows = [{ id: 'ann' }, { id: 'bob' }]
  assert.deepEqual(keepMatches(rows, levels), [{ id: 'ann' }])
  assert.deepEqual(keepMatches(rows, { ...levels, matches: null }), rows)  // no filter active: every row
  assert.deepEqual(keepMatches(rows, null), rows)
})

const rowScope = { workspaces: [{ id: 'w1', name: 'Alpha' }, { id: 'w2', name: 'Beta' }, { id: 'w3', name: 'Gamma' }],
  workspace_chips: { shown: [{ id: 'w1', name: 'Alpha' }, { id: 'w2', name: 'Beta' }], more: 1 },
  departments: [{ id: 'd1', name: 'Finance' }], department_chips: { shown: [{ id: 'd1', name: 'Finance' }], more: 0 }, owner: 'ann' }
const listOptions = { workspaces: [{ id: 'w1', name: 'Alpha' }], departments: [{ id: 'd1', name: 'Finance' }], owners: [{ id: 'ann', name: 'ann' }] }

test('list rows carry their own scope: chips, sort text, server options with a none choice, the owner in the query', () => {
  assert.deepEqual(rowEntries(rowScope, 'workspace').shown.map(x => x.name), ['Alpha', 'Beta'])
  assert.equal(rowEntries(rowScope, 'workspace').more, 1)
  assert.deepEqual(rowEntries(null, 'department'), { shown: [], more: 0, all: [] })
  assert.equal(rowSortText(rowScope, 'workspace'), 'Alpha, Beta, Gamma')
  assert.equal(rowSortText(undefined, 'workspace'), '')
  assert.deepEqual(rowOptions(listOptions, 'owner'), [{ value: NONE, label: 'No owner' }, { value: 'ann', label: 'ann' }])
  assert.deepEqual(rowOptions(listOptions, 'department'), [{ value: NONE, label: 'No department' }, { value: 'd1', label: 'Finance' }])
  assert.deepEqual(rowOptions(null, 'workspace'), [{ value: NONE, label: 'No workspace' }])
  assert.equal(levelsQuery({ workspaces: ['w1'], departments: ['d1'], owners: ['ann', NONE] }), '?workspace=w1&department=d1&owner=ann%2C__none__')
  assert.deepEqual(idsFromSearch('?owner=ann,bob&ws=w1', 'owner'), ['ann', 'bob'])
  assert.equal(searchWithIds('?ws=w1', 'owner', ['ann']), 'ws=w1&owner=ann')
  assert.equal(filterActive({ workspaces: [], departments: [], owners: [] }), false)
  assert.equal(filterActive({ workspaces: [], departments: ['d1'] }), true)
  assert.equal(filterActive(null), false)
})

test('the role / owner chip says Unowned, the old text, the owner or User', () => {
  assert.equal(ownerChipView({ role: 'service', state: 'unowned', label: 'Unowned' }).text, 'Service · Unowned')
  assert.equal(ownerChipView({ role: 'service', state: 'unowned', label: 'Unowned' }).tone, 'warn')
  assert.equal(ownerChipView({ role: 'service', state: 'owned', label: 'Ann Lee' }).text, 'Service · Ann Lee')
  assert.equal(ownerChipView({ role: 'service', state: 'legacy', label: 'team-a' }).tone, 'info')
  assert.equal(ownerChipView({ role: 'user', state: 'owned', label: 'User' }).text, 'User')
  assert.equal(ownerChipView(null), null)
  assert.equal(ownerSortText(null), '')
  const chips = [{ role: 'service', state: 'unowned' }, { role: 'service', state: 'legacy' }, { role: 'service', state: 'owned' }, { role: 'user', state: 'owned' }]
  assert.equal(unownedCount(chips), 2)
  assert.equal(unownedLine(0, 'agent'), '')
  assert.equal(unownedLine(1, 'agent'), '1 agent has no accountable owner.')
  assert.equal(unownedLine(3, 'agent'), '3 agents have no accountable owner.')
})

test('the owner picker offers "No owner" and active users only', () => {
  const opts = ownerOptions([{ id: 'zed', display_name: 'Zed', status: 'active', kind: 'user' }, { id: 'ann', display_name: 'ann', status: 'active', kind: 'user' },
    { id: 'old', display_name: 'Old', status: 'disabled', kind: 'user' }, { id: 'g', status: 'active', kind: 'group' }])
  assert.deepEqual(opts, [{ value: '', label: 'No owner' }, { value: 'ann', label: 'ann' }, { value: 'zed', label: 'Zed (zed)' }])
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('chips, the multi-select and the owner chip render (words, roles, states)', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-scope-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import MultiSelect from ${P('components', 'ds', 'MultiSelect.jsx')}
import ScopeFilters, { RowChips, RowScopeFilters, ScopeChips } from ${P('components', 'ds', 'ScopeFilters.jsx')}
import OwnerChip from ${P('components', 'ds', 'OwnerChip.jsx')}
const levels = ${JSON.stringify(levels)}
const f = { workspaces: ['w1'], departments: [] }
const rowScope = ${JSON.stringify(rowScope)}
const listOptions = ${JSON.stringify(listOptions)}
console.log('@@' + JSON.stringify({
  chips: renderToString(<ScopeChips levels={levels} kind="users" id="ann" dimension="workspace" />),
  none: renderToString(<ScopeChips levels={levels} kind="users" id="bob" dimension="workspace" />),
  notLoaded: renderToString(<ScopeChips levels={null} kind="users" id="bob" dimension="workspace" />),
  select: renderToString(<MultiSelect label="Workspace" options={[{ value: 'w1', label: 'Alpha' }]} selected={['w1']} onChange={() => {}} testid="ms" />),
  filters: renderToString(<MemoryRouter><ScopeFilters levels={levels} filter={f} onChange={() => {}} /></MemoryRouter>),
  failed: renderToString(<ScopeFilters levels={null} error="boom" filter={{ workspaces: [], departments: [] }} onChange={() => {}} />),
  rowChips: renderToString(<RowChips scope={rowScope} dimension="workspace" />),
  rowNone: renderToString(<RowChips scope={{ workspaces: [], departments: [] }} dimension="department" />),
  rowMissing: renderToString(<RowChips scope={undefined} dimension="department" />),
  rowFilters: renderToString(<RowScopeFilters options={listOptions} filter={{ workspaces: [], departments: [], owners: ['ann'] }} onChange={() => {}} noun="tools" />),
  rowFiltersNoDepts: renderToString(<RowScopeFilters options={{ workspaces: [{ id: 'w1', name: 'Alpha' }], departments: [], owners: [] }} filter={{ workspaces: [], departments: [], owners: [] }} onChange={() => {}} />),
  rowFiltersFailed: renderToString(<RowScopeFilters options={null} error="boom" filter={{ workspaces: [], departments: [], owners: [] }} onChange={() => {}} />),
  owner: renderToString(<><OwnerChip chip={{ role: 'service', state: 'unowned', label: 'Unowned' }} /><OwnerChip chip={{ role: 'user', state: 'owned', label: 'User' }} /></>),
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
    // the first two chips and "+1" (with every name readable), never a third chip
    assert.ok(h.chips.includes('Alpha') && h.chips.includes('Beta') && !/>Gamma</.test(h.chips) && h.chips.includes('+1') && h.chips.includes('Gamma'))
    // a person with none says None in words; an answer that is not loaded is a dash, never a wrong claim
    assert.ok(h.none.includes('None') && !h.none.includes('+'))
    assert.ok(h.notLoaded.includes('—'))
    // the multi-select names what is chosen and is a labelled, collapsed disclosure
    assert.ok(h.select.includes('aria-expanded="false"') && h.select.includes('Workspace') && h.select.includes('Alpha'))
    // the filter bar: a Workspace dropdown from the server's options; a Department one only when departments exist
    assert.ok(h.filters.includes('data-testid="filter-workspace"') && h.filters.includes('data-testid="filter-department"') && h.filters.includes('role="group"'))
    // a failed read says so in an alert
    assert.ok(h.failed.includes('role="alert"') && h.failed.includes('unavailable') && !h.failed.includes('filter-department'))
    // list rows: the same chips from the row's own scope; a row with none says None; a missing scope is a dash
    assert.ok(h.rowChips.includes('Alpha') && h.rowChips.includes('+1') && !/>Gamma</.test(h.rowChips))
    assert.ok(h.rowNone.includes('None') && h.rowMissing.includes('—'))
    // the list filter bar: Workspace always, Department and Owner when the server offers any (or one is chosen), grouped and labelled
    assert.ok(h.rowFilters.includes('filter-workspace') && h.rowFilters.includes('filter-department') && h.rowFilters.includes('filter-owner') && h.rowFilters.includes('role="group"') && h.rowFilters.includes('aria-label="Filter tools by'))
    assert.ok(h.rowFiltersNoDepts.includes('filter-workspace') && !h.rowFiltersNoDepts.includes('filter-department') && !h.rowFiltersNoDepts.includes('filter-owner'))
    assert.ok(h.rowFiltersFailed.includes('role="alert"') && h.rowFiltersFailed.includes('unavailable'))
    assert.ok(h.owner.includes('Service · Unowned') && h.owner.includes('data-testid="owner-chip-unowned"') && h.owner.includes('>User<'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
