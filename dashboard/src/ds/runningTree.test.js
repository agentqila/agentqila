import test from 'node:test'
import assert from 'node:assert/strict'
import { etaItems, group, DASH } from './runningGroups.js'
import {
  buildForest, defaultOpen, isOpen, parentIds, setAll, search, highlight, summaryOf, durText, showingText, noMatchText,
  foldKey, readFolds, writeFolds, FOLD_PREFIX, FOLD_MAX,
} from './runningTree.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const nowS = NOW / 1000
const R0 = '7134db3d-0000-0000-0000-000000000001'
const id = (n) => `${String(n).padStart(8, '0')}-1111-0000-0000-000000000000`
const row = (o) => ({ run_id: R0, parent_run_id: '', client: 'claude_code', agent_type: '', name: '', activity: 'computing', state: 'not_enough_history', n: 1, min_n: 30, requests: 2, last_activity: nowS - 5, started_at: nowS - 600, model: 'claude-opus-5-5', ...o })
const forestOf = (runs, opts) => buildForest(group(etaItems({ runs })), opts)

test('the tree nests every run under its own parent at every depth, root first', () => {
  const f = forestOf([row({}), row({ run_id: id(1), parent_run_id: R0, agent_type: 'Explore', name: 'Scan' }),
    row({ run_id: id(2), parent_run_id: id(1), name: 'Deep' }), row({ run_id: id(3), parent_run_id: id(2), name: 'Deeper' })])
  assert.equal(f.length, 1)
  const r = f[0]
  assert.equal(r.id, R0); assert.equal(r.depth, 0); assert.equal(r.kind, 'session')
  assert.deepEqual(r.children.map(c => c.id), [id(1)])
  assert.deepEqual(r.children[0].children.map(c => c.id), [id(2)])
  assert.equal(r.children[0].children[0].children[0].depth, 3)
  assert.equal(r.total, 3, 'all descendants'); assert.equal(r.children[0].total, 2)
})

test('a loop in the parents still shows every run once', () => {
  const f = forestOf([row({ run_id: id(1), parent_run_id: id(2) }), row({ run_id: id(2), parent_run_id: id(1) })])
  const ids = []
  const walk = n => { if (n.item) ids.push(n.id); n.children.forEach(walk) }
  f.forEach(walk)
  assert.deepEqual(ids.sort(), [id(1), id(2)].sort())
})

test('a redacted parent is a node with no id and no link at every depth; its key is opaque', () => {
  const f = forestOf([row({ run_id: id(1), parent_run_id: 'bbbbbbbb-0000', parent_visible: false, name: 'Orphan' }),
    row({ run_id: id(2), parent_run_id: id(1), name: 'Grandchild' })])
  const r = f[0]
  assert.equal(r.kind, 'redacted'); assert.equal(r.item, null); assert.equal(r.short, ''); assert.equal(r.href, null)
  assert.ok(!JSON.stringify({ k: r.key, d: r.domId }).includes('bbbbbbbb'))
  assert.deepEqual(r.children.map(c => c.id), [id(1)])
  assert.deepEqual(r.children[0].children.map(c => c.id), [id(2)])
})

test('depth cap: runs below the cap are counted as "n more" under the last visible parent, not hidden silently', () => {
  const runs = [row({})]
  for (let i = 1; i <= 5; i++) runs.push(row({ run_id: id(i), parent_run_id: i === 1 ? R0 : id(i - 1) }))
  const r = forestOf(runs, { maxDepth: 2 })[0]
  const last = r.children[0].children[0]
  assert.equal(last.depth, 2); assert.equal(last.children.length, 0); assert.equal(last.more, 3)
  assert.equal(r.total, 5, 'the total still counts the runs below the cap')
})

test('collapse default: a parent with more than 3 direct children starts collapsed, otherwise expanded; leaves have no fold', () => {
  const kids = n => [row({}), ...Array.from({ length: n }, (_, i) => row({ run_id: id(i + 1), parent_run_id: R0 }))]
  assert.equal(defaultOpen(forestOf(kids(3))[0]), true)
  assert.equal(defaultOpen(forestOf(kids(4))[0]), false)
  assert.equal(defaultOpen(forestOf(kids(4))[0].children[0]), null)
})

test('nested folds: a saved choice wins over the default, a search auto-expand wins over both; Expand/Collapse all reach every level', () => {
  const runs = [row({}), ...Array.from({ length: 4 }, (_, i) => row({ run_id: id(i + 1), parent_run_id: R0 })), row({ run_id: id(9), parent_run_id: id(1) })]
  const f = forestOf(runs)
  const r = f[0], c1 = r.children.find(c => c.id === id(1))
  assert.equal(isOpen(r, {}), false); assert.equal(isOpen(c1, {}), true)
  assert.equal(isOpen(r, { [r.key]: true }), true)
  assert.equal(isOpen(c1, { [c1.key]: false }), false)
  assert.equal(isOpen(c1, { [c1.key]: false }, new Set([c1.key])), true)
  assert.deepEqual(parentIds(f).sort(), [r.key, c1.key].sort())
  const all = setAll(f, true, { other: false })
  assert.equal(all[r.key], true); assert.equal(all[c1.key], true); assert.equal(all.other, false)
  assert.equal(setAll(f, false, {})[c1.key], false)
})

test('search matches name, agent type, task title, client, model and run id prefix; ancestors auto-expand, counts are runs', () => {
  const runs = [row({}), row({ run_id: id(1), parent_run_id: R0, agent_type: 'Explore', name: 'Scan the repo' }),
    row({ run_id: id(2), parent_run_id: id(1), agent_type: 'general-purpose', name: 'Review graphs', model: 'claude-haiku' }),
    row({ run_id: 'cafe0000-0000', client: 'codex', name: '' })]
  const f = forestOf(runs)
  const s = search(f, 'graphs')
  assert.equal(s.active, true); assert.equal(s.matches, 1); assert.equal(s.total, 4)
  assert.ok(s.matched.has(id(2)))
  assert.ok(s.show.has(R0) && s.show.has(id(1)) && s.show.has(id(2)) && !s.show.has('cafe0000-0000'))
  const r = f.find(n => n.id === R0)
  assert.ok(s.autoOpen.has(r.key) && s.autoOpen.has(r.children[0].key))
  assert.equal(search(f, 'EXPLORE').matches, 1)
  assert.equal(search(f, 'haiku').matches, 1)
  assert.equal(search(f, 'codex').matches, 1)
  assert.equal(search(f, '7134db3d').matches, 1, 'the shown short id')
  assert.equal(search(f, '7134').matches, 1, 'an id prefix')
  assert.equal(search(f, '0000-0000').matches, 0, 'the middle of an id is not a match')
  assert.equal(search(f, '  ').active, false)
  assert.equal(search(f, 'zzz').matches, 0)
})

test('search never matches a hidden parent by its id', () => {
  const f = forestOf([row({ run_id: id(1), parent_run_id: 'bbbbbbbb-0000', parent_visible: false, hidden_root: 'bbbbbbbb-0000', name: 'Orphan' })])
  assert.equal(search(f, 'bbbb').matches, 0)
  assert.equal(search(f, 'orphan').matches, 1)
})

test('highlight splits text into marked and plain parts, case-insensitive, all occurrences', () => {
  assert.deepEqual(highlight('Scan graphs, Graphs', 'graphs'), [{ text: 'Scan ', mark: false }, { text: 'graphs', mark: true }, { text: ', ', mark: false }, { text: 'Graphs', mark: true }])
  assert.deepEqual(highlight('abc', ''), [{ text: 'abc', mark: false }])
  assert.deepEqual(highlight('', 'x'), [])
})

test('summary: all descendants counted, running time from the earliest start, soonest finish is an existing estimate, dashes when unknown', () => {
  const f = forestOf([row({ started_at: nowS - 3600 }),
    row({ run_id: id(1), parent_run_id: R0, state: 'estimate', p50_s: 600, p10_s: 300, p90_s: 900, started_at: nowS - 120 }),
    row({ run_id: id(2), parent_run_id: id(1), state: 'estimate', p50_s: 120, p10_s: 60, p90_s: 200, interval_shown: false, started_at: nowS - 60 }),
    row({ run_id: id(3), parent_run_id: R0, state: 'maybe_waiting', p50_s: 30, idle_s: 200 })])
  const s = summaryOf(f[0], NOW)
  assert.equal(s.countText, '3 sub-agents')
  assert.equal(s.runningText, '1 h')
  assert.equal(s.soonestText, '~2 min left est.', 'the smallest live estimate, frozen countdowns are not a finish')
  const leaf = summaryOf(forestOf([row({ started_at: undefined })])[0], NOW)
  assert.equal(leaf.countText, '0 sub-agents'); assert.equal(leaf.runningText, DASH); assert.equal(leaf.soonestText, DASH)
  assert.equal(summaryOf(f[0].children[0], NOW).countText, '1 sub-agent')
})

test('durations and the search sentences', () => {
  assert.equal(durText(5000), '5 s'); assert.equal(durText(125000), '2 min'); assert.equal(durText(3900000), '1 h 5 min'); assert.equal(durText(null), DASH)
  assert.equal(showingText(3, 12), 'Showing 3 of 12 runs'); assert.equal(showingText(1, 1), 'Showing 1 of 1 run')
  assert.equal(noMatchText('x'), 'No running run matches "x"')
})

test('fold storage: namespaced per user and workspace, survives broken storage, capped in size', () => {
  assert.equal(foldKey('ana', 'ws:1'), `${FOLD_PREFIX}:ana:ws%3A1`)
  assert.equal(foldKey('', ''), `${FOLD_PREFIX}:local:default`)
  const mem = new Map(), st = { getItem: k => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) }
  assert.equal(writeFolds(st, 'k', { a: true, b: false }), true)
  assert.deepEqual(readFolds(st, 'k'), { a: true, b: false })
  const boom = { getItem() { throw new Error('x') }, setItem() { throw new Error('x') } }
  assert.deepEqual(readFolds(boom, 'k'), {}); assert.equal(writeFolds(boom, 'k', {}), false)
  assert.deepEqual(readFolds(null, 'k'), {})
  mem.set('bad', '{not json'); assert.deepEqual(readFolds(st, 'bad'), {})
  mem.set('odd', '{"a":"yes","b":1}'); assert.deepEqual(readFolds(st, 'odd'), {})
  const big = Object.fromEntries(Array.from({ length: FOLD_MAX + 50 }, (_, i) => ['r' + i, true]))
  writeFolds(st, 'big', big)
  assert.equal(Object.keys(readFolds(st, 'big')).length, FOLD_MAX)
  assert.ok('r' + (FOLD_MAX + 49) in readFolds(st, 'big'), 'the newest choices are kept')
})

test('progress: elapsed against elapsed plus the existing estimate; none without a live estimate', async () => {
  const { progressOf } = await import('./runningTree.js')
  assert.equal(progressOf({ state: 'estimate', p50_s: 300, p10_s: 100, p90_s: 400, elapsed_active_s: 100 }), 0.25)
  assert.equal(progressOf({ state: 'maybe_waiting', p50_s: 300, elapsed_active_s: 100 }), null)
  assert.equal(progressOf({ state: 'estimate', p50_s: 300 }), null)
  assert.equal(progressOf(null), null)
})

test('running-now-v3: no progress bar and no soonest finish from an estimate that is not trusted (wide spread, mixed kinds, rough)', async () => {
  const { progressOf } = await import('./runningTree.js')
  const ok = { state: 'estimate', p50_s: 300, p10_s: 100, p90_s: 400, elapsed_active_s: 100 }
  assert.equal(progressOf(ok), 0.25)
  assert.equal(progressOf({ ...ok, p10_s: 10, p90_s: 4000 }), null)
  assert.equal(progressOf({ ...ok, p10_s: null, p90_s: null }), null)
  const forest = buildForest(group(etaItems({ runs: [
    { run_id: R0, state: 'estimate', activity: 'computing', last_activity: nowS - 5, started_at: nowS - 600 },
    { run_id: id(1), parent_run_id: R0, state: 'estimate', activity: 'computing', p50_s: 60, p10_s: 5, p90_s: 900, last_activity: nowS - 5, started_at: nowS - 300 },
  ] })))
  assert.equal(summaryOf(forest[0], NOW).soonestText, DASH)
})

test('running-now-v3: a parent summary says since start, not running', () => {
  const forest = buildForest(group(etaItems({ runs: [
    { run_id: R0, state: 'estimate', activity: 'computing', last_activity: nowS - 5, started_at: nowS - 600 },
    { run_id: id(1), parent_run_id: R0, state: 'estimate', activity: 'computing', last_activity: nowS - 5, started_at: nowS - 300 },
  ] })))
  assert.equal(summaryOf(forest[0], NOW).sinceText, '10 min')
})
