// The Organization tree's pure logic: merging pages of children, the flat rows, windowing, type-ahead, the URL, the level coupling.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  emptyState, mergeNodes, forget, rowsOf, windowRange, typeAhead, readUrl, writeUrl, levelOf, levelWrites, LEVELED_PAGES, badgeLine, pickTab,
  expandFor, usd, VIRTUALIZE_AFTER, ROW_HEIGHT, loadLooking, saveLooking, clearLooking, lookingFromSearch,
} from './orgTree.js'
import { treeKey } from './explorer.js'

const node = (id, parent, depth, pos, set, extra = {}) => ({ id, name: id, kind: parent ? (depth === 1 ? 'department' : 'workspace') : 'org', parent_id: parent, depth, has_children: !!extra.kids, posinset: pos, setsize: set, selectable: true, ...extra })

function sample() {
  let s = mergeNodes(emptyState(), [node('org', null, 0, 1, 1, { kids: true }), node('fin', 'org', 1, 1, 2, { kids: true }), node('ops', 'org', 1, 2, 2, { kids: true })], { org: { total: 2, next: null } })
  s = mergeNodes(s, [node('f1', 'fin', 2, 1, 2), node('f2', 'fin', 2, 2, 2)], { fin: { total: 4, next: '2' } })
  return s
}

test('rows follow expansion, show a load-more row for a partly loaded parent and a loading row while fetching', () => {
  const s = sample()
  assert.deepEqual(rowsOf(s, { expanded: new Set() }).map(r => r.id), ['org'])
  assert.deepEqual(rowsOf(s, { expanded: new Set(['org']) }).map(r => r.id), ['org', 'fin', 'ops'])
  const open = rowsOf(s, { expanded: new Set(['org', 'fin']) })
  assert.deepEqual(open.map(r => r.id), ['org', 'fin', 'f1', 'f2', 'more:fin', 'ops'])
  assert.equal(open.find(r => r.id === 'more:fin').name, 'Load more (2 more)')
  assert.equal(open.find(r => r.id === 'f2').posinset, 2)
  assert.equal(open.find(r => r.id === 'fin').expanded, true)
  const busy = rowsOf(s, { expanded: new Set(['org', 'ops']), loading: new Set(['ops']) })
  assert.ok(busy.some(r => r.id === 'loading:ops' && r.loading))
})

test('a next page appends in order, a refetch replaces, forget drops a subtree', () => {
  let s = sample()
  s = mergeNodes(s, [node('f3', 'fin', 2, 3, 4), node('f4', 'fin', 2, 4, 4)], { fin: { total: 4, next: null } })
  assert.deepEqual(s.children.fin, ['f1', 'f2', 'f3', 'f4'])
  assert.ok(!rowsOf(s, { expanded: new Set(['org', 'fin']) }).some(r => r.loadMore), 'no more rows when the cursor is empty')
  s = mergeNodes(s, [node('f1', 'fin', 2, 1, 4, { name: 'renamed' })], {})
  assert.equal(s.nodes.f1.name, 'renamed')
  assert.equal(s.children.fin.length, 4)
  const gone = forget(s, 'fin')
  assert.ok(!gone.nodes.f1 && !gone.children.fin && gone.nodes.fin, 'children dropped, the node stays')
})

test('windowing: nothing is windowed up to 200 rows, 1000 rows mount a small window plus the focused row', () => {
  assert.equal(windowRange({ total: VIRTUALIZE_AFTER }).windowed, false)
  const w = windowRange({ total: 1000, scrollTop: 0, viewport: 480 })
  assert.equal(w.windowed, true)
  assert.ok(w.end - w.start < 250, `window of ${w.end - w.start}`)
  assert.equal(w.before + (w.end - w.start) * ROW_HEIGHT + w.after, 1000 * ROW_HEIGHT, 'the scroll height stays true')
  const mid = windowRange({ total: 1000, scrollTop: 400 * ROW_HEIGHT, viewport: 480, focusIndex: 5 })
  assert.equal(mid.extra, 5, 'a focused row outside the window is still mounted')
  assert.equal(windowRange({ total: 1000, scrollTop: 0, focusIndex: 3 }).extra, -1)
})

test('keyboard: the treeKey map works on these rows and type-ahead jumps by first letters, wrapping', () => {
  const rows = rowsOf(sample(), { expanded: new Set(['org', 'fin']) })
  assert.equal(treeKey(rows, 'org', 'ArrowDown').select, 'fin')
  assert.equal(treeKey(rows, 'fin', 'ArrowRight').select, 'f1')
  assert.equal(treeKey(rows, 'ops', 'ArrowRight').toggle, 'ops')
  assert.equal(treeKey(rows, 'f1', 'ArrowLeft').select, 'fin')
  assert.equal(treeKey(rows, 'fin', 'ArrowLeft').toggle, 'fin')
  assert.equal(treeKey(rows, 'org', 'End').select, 'ops')
  assert.equal(treeKey(rows, 'more:fin', 'Enter').open, 'more:fin')
  assert.equal(typeAhead(rows, 'org', 'o'), 'ops')
  assert.equal(typeAhead(rows, 'ops', 'o'), 'org', 'wraps')
  assert.equal(typeAhead(rows, 'org', 'f'), 'fin')
  assert.equal(typeAhead(rows, 'org', 'zz'), null)
  assert.equal(typeAhead(rows, 'org', 'load'), null, 'the load-more row is not a name to jump to')
})

test('the URL keeps the node and the tab; the Overview is written like any tab (no tab opens the landing tab)', () => {
  assert.deepEqual(readUrl('?node=dep_fin&tab=cost'), { node: 'dep_fin', tab: 'cost' })
  assert.deepEqual(readUrl('?node=dep_fin&tab=budget'), { node: 'dep_fin', tab: 'cost' }, 'the old Budget key opens Cost')
  assert.deepEqual(readUrl(''), { node: '', tab: '' })
  assert.equal(writeUrl('', { node: 'dep_fin', tab: 'budget' }), '?node=dep_fin&tab=budget')
  assert.equal(writeUrl('?node=a&tab=budget', { node: 'b', tab: 'overview' }), '?node=b&tab=overview')
  assert.equal(writeUrl('?node=a&tab=budget', { node: 'b', tab: '' }), '?node=b')
  assert.equal(writeUrl('?x=1', { node: '', tab: '' }), '?x=1')
  assert.equal(readUrl(`?node=${'x'.repeat(300)}`).node.length, 96)
})

test('selecting a node remembers its level for the leveled pages, and Back clears exactly that', () => {
  const dept = { id: 'dep_fin', name: 'Finance', kind: 'department', view_as_context: { level: 'department', department: 'dep_fin', workspace: '' } }
  assert.deepEqual(levelOf(dept), { level: 'department', department: 'dep_fin', workspace: '' })
  const w = levelWrites(dept)
  assert.deepEqual(w.map(x => x.page), LEVELED_PAGES)
  assert.ok(w.every(x => x.level === 'department' && x.department === 'dep_fin'))
  assert.deepEqual(levelWrites({ view_as_context: { level: 'workspace', department: 'dep_fin', workspace: 'ws_1' } })[0], { page: 'overview', level: 'workspace', department: '' })
  assert.deepEqual(levelWrites({}), [])
  const store = new Map()
  const st = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) }
  assert.equal(loadLooking(st), null)
  saveLooking(dept, st)
  assert.equal(loadLooking(st).name, 'Finance')
  clearLooking(st)
  assert.equal(loadLooking(st), null)
  assert.equal(loadLooking({ getItem() { throw new Error('blocked') } }), null, 'blocked storage is not an error')
})

test('small helpers: badge line, tab pick, search expansion, money', () => {
  assert.equal(badgeLine({ kind: 'department', badges: { workspaces: 2, people: 5, issues: 1 } }), '2 ws · 5 people · 1 open')
  assert.equal(badgeLine({ kind: 'workspace', badges: { workspaces: 1, people: 3, issues: 0 } }), '3 people')
  assert.equal(badgeLine({ kind: 'org', badges: null }), '')
  assert.equal(pickTab([{ key: 'overview' }, { key: 'cost' }], 'budget'), 'cost', 'the old Budget key opens Cost')
  assert.equal(pickTab([{ key: 'overview' }, { key: 'monitor' }, { key: 'cost' }], 'monitor'), 'monitor')
  assert.equal(pickTab([{ key: 'overview' }], 'cost'), 'overview')
  const org = [{ key: 'overview' }, { key: 'setup' }, { key: 'members' }, { key: 'monitor' }, { key: 'cost' }]
  assert.equal(pickTab(org, ''), 'setup', 'no tab named: the Admin area opens on Setup, not the Overview')
  assert.equal(pickTab(org, 'overview'), 'overview', 'the Overview stays one click away')
  assert.equal(pickTab([{ key: 'overview' }, { key: 'cost' }], ''), 'cost', 'no Setup, Members or Monitor: the first tab that is not the Overview')
  assert.equal(lookingFromSearch('?looking=department'), 'Looking at: Department')
  assert.equal(lookingFromSearch('?looking=bogus'), '')
  assert.deepEqual([...expandFor({ matches: { expand: ['a'] }, path: ['b'] })].sort(), ['a', 'b'])
  assert.equal(usd(1234.5), '$1,235')
  assert.equal(usd(12.5), '$12.50')
  assert.equal(usd(null), '—')
})
