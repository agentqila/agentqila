import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { sameJson, keepIfSame, keepWhileRefreshing, beginRun } from './keepWhileRefreshing.js'

test('sameJson: structural equality', () => {
  assert.ok(sameJson({ a: [1, { b: 2 }], c: null }, { c: null, a: [1, { b: 2 }] }))
  assert.ok(!sameJson({ a: 1 }, { a: 2 }))
  assert.ok(!sameJson([1], [1, 2]))
  assert.ok(!sameJson([], {}))
  assert.ok(!sameJson({ a: undefined }, { b: undefined }))
  assert.ok(sameJson(null, null))
  assert.ok(!sameJson(null, {}))
})

test('keepIfSame returns the previous object when nothing changed', () => {
  const prev = { x: [1, 2] }
  assert.equal(keepIfSame(prev, { x: [1, 2] }), prev)
  const next = { x: [1, 3] }
  assert.equal(keepIfSame(prev, next), next)
})

test('keepWhileRefreshing: an absent answer never blanks what is shown', () => {
  const prev = { rows: [1] }
  assert.equal(keepWhileRefreshing(prev, null), prev)
  assert.equal(keepWhileRefreshing(prev, undefined), prev)
  assert.equal(keepWhileRefreshing(undefined, null), null)
  assert.equal(keepWhileRefreshing(null, { a: 1 }).a, 1)
  assert.equal(keepWhileRefreshing(prev, { rows: [1] }), prev)
})

test('beginRun: the same read again keeps data and signals no loading', () => {
  const prev = { loading: false, data: { a: 1 }, error: '' }
  const s = beginRun(prev, true)
  assert.equal(s.loading, false)
  assert.equal(s.revalidating, true)
  assert.equal(s.data, prev.data)
})

test('beginRun: a different read, or no data yet, signals loading', () => {
  assert.equal(beginRun({ loading: false, data: { a: 1 }, error: '' }, false).loading, true)
  assert.equal(beginRun({ loading: true, data: null, error: '' }, true).loading, true)
  assert.equal(beginRun({ loading: false, data: null, error: 'x' }, true).error, '')
})

// Guard against the Overview bug (de8130f2): an effect keyed on a live-event counter that empties its state first.
// Opt out on purpose with a `flicker-ok` comment inside the effect.
const SRC = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
function walk(dir, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name)
    if (e.isDirectory()) { if (e.name !== 'wasm') walk(p, out) } else if (/\.(jsx?|mjs)$/.test(e.name) && !/\.test\./.test(e.name)) out.push(p)
  }
  return out
}
export function findBlankingEffects(text) {
  const hits = []
  const re = /useEffect\(\(\) => \{\s*(?:let (?:dead|live|stale) = (?:false|true)\s*)?(set\w+\((?:\{\}|null|\[\]|''|0)\))/g
  let m
  while ((m = re.exec(text))) {
    const rest = text.slice(m.index)
    const end = /\}, \[([^\]]*)\]\)/.exec(rest)
    if (!end) continue
    const body = rest.slice(0, end.index)
    if (/flicker-ok/.test(body)) continue
    if (/\b(debounced|debouncedEventCount|tick|again|refreshKey|now)\b/.test(end[1])) hits.push({ call: m[1], deps: end[1] })
  }
  return hits
}

test('the guard finds the banned pattern (self-check)', () => {
  const bad = "useEffect(() => {\n    let dead = false\n    setTrends({})\n    go()\n  }, [win, tick])"
  assert.equal(findBlankingEffects(bad).length, 1)
  assert.equal(findBlankingEffects(bad.replace('setTrends({})', 'setTrends({}) // flicker-ok: window changed')).length, 0)
  assert.equal(findBlankingEffects(bad.replace('[win, tick]', '[win]')).length, 0)
})

test('no effect keyed on a live-event counter empties its state before refetching', () => {
  const found = []
  for (const f of walk(SRC)) {
    for (const h of findBlankingEffects(fs.readFileSync(f, 'utf8'))) found.push(`${path.relative(SRC, f)}: ${h.call} in effect on [${h.deps}]`)
  }
  assert.deepEqual(found, [])
})
