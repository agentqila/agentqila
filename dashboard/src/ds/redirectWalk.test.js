// The redirect walk (plan section 7, item 4): every old URL, unprefixed and under /w/<ws>, lands on a registered tab, keeps its query and
// hash, is served by the alias redirect (not by a page that could 404), and an element the old page showed is on the target.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { ROUTE_ALIASES, POST_PLAN_ALIASES, WIRED_ALIASES, resolveAlias } from './routeAliases.js'
import { routesOf, harvest } from '../../scripts/ia-harvest.mjs'

const SRC = fileURLToPath(new URL('..', import.meta.url))
const baseline = JSON.parse(readFileSync(new URL('../../ia-data/baseline.json', import.meta.url), 'utf8'))
const routes = routesOf(SRC)
const byPath = new Map(routes.map((r) => [r.path, r.component]))
const current = harvest(SRC)
const ALL = [...ROUTE_ALIASES, ...POST_PLAN_ALIASES]

test('every alias is wired, and its old path is served by the AliasRedirect route', () => {
  assert.deepEqual([...WIRED_ALIASES].sort(), ALL.map(([f]) => f).sort())
  for (const [from] of ALL) assert.equal(byPath.get(from), 'AliasRedirect', `${from} must render the redirect`)
})

test('old URLs (plain and under /w/<ws>) land on a registered route with query and hash kept', () => {
  for (const [from, to, hash] of ALL) {
    for (const prefix of ['', '/w/ws1']) {
      const got = resolveAlias(`${prefix}${from}`, '?run=r1&x=2', '#anchor', WIRED_ALIASES)
      assert.ok(got, `${prefix}${from}`)
      const [pathAndQuery, frag] = got.split('#')
      const [path, query] = pathAndQuery.split('?')
      assert.equal(query, 'run=r1&x=2', `${from} keeps its query`)
      assert.equal(frag, 'anchor', `${from} keeps the hash of the old URL`)
      assert.ok(path.startsWith(prefix), `${from} keeps the workspace prefix`)
      const bare = path.slice(prefix.length) || '/'
      assert.ok(bare === to || (to === '/' && bare === '/'), `${from} -> ${bare} (table: ${to})`)
      assert.ok(byPath.has(bare), `${bare} is not a registered route (the old URL would 404)`)
      assert.notEqual(byPath.get(bare), 'AliasRedirect', `${bare} must be a page, not another redirect`)
      // the table's own hash applies only when the old URL had none
      const plain = resolveAlias(`${prefix}${from}`, '', '', WIRED_ALIASES)
      assert.equal(plain.includes('#') ? plain.split('#')[1] : '', hash || '')
    }
  }
})

test('an element the old page showed is present on its target (the ledger harvest, pages the baseline knows)', () => {
  let checked = 0
  for (const [from, to] of ALL) {
    const base = baseline.pages[from]
    if (!base || !base.testids.length) continue
    const target = current.pages[to] || current.pages['/']
    assert.ok(target, to)
    const have = new Set([...target.testids, ...current.shared.testids])
    const known = base.testids.filter((t) => have.has(t))
    assert.ok(known.length > 0, `${from}: none of its ${base.testids.length} testids is on ${to}`)
    checked += 1
  }
  assert.ok(checked >= 15, `only ${checked} aliases were checked against the baseline`)
})

test('routes that stay as they are (traces, classic pages) need no redirect and are still routed', () => {
  for (const p of ['/traces', '/trace', '/agent-run', '/handoffs', '/context-analytics', '/classic/trace']) {
    assert.ok(byPath.has(p), p)
    assert.notEqual(byPath.get(p), 'AliasRedirect', p)
  }
})
