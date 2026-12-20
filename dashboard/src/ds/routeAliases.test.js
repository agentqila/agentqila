import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ROUTE_ALIASES, KEPT_PATHS, UNCHANGED_PATHS, VOCAB_ALIASES, resolveAlias, aliasPaths } from './routeAliases.js'
import { PAGE_NAMES } from '../shell.js'

const ledger = JSON.parse(readFileSync(new URL('../../ia-data/ia-ledger.json', import.meta.url), 'utf8'))
const baseline = JSON.parse(readFileSync(new URL('../../ia-data/baseline.json', import.meta.url), 'utf8'))

test('aliases: 23 old paths, unique, no chains, no self-redirects', () => {
  assert.equal(ROUTE_ALIASES.length, 23)
  const from = aliasPaths()
  assert.equal(new Set(from).size, 23)
  for (const [f, t] of ROUTE_ALIASES) { assert.notEqual(f, t); assert.ok(!from.includes(t), `${f} -> ${t} is a chain`); assert.ok(t.startsWith('/')) }
  for (const k of KEPT_PATHS) assert.ok(!from.includes(k))
})

test('aliases: the table matches the plan and the ledger (`to` of every old page)', () => {
  for (const [f, t, h] of ROUTE_ALIASES) {
    const e = ledger.pages[f]
    assert.ok(e, `${f} has no ledger entry`)
    if (f === '/quality') continue
    assert.equal(`${t}${h ? `#${h}` : ''}`, e.to, f)
  }
  // every ledger page that moves is an alias; the rest keep their URL or are tab roots the plan names
  const moving = Object.entries(ledger.pages).filter(([p, e]) => e.to !== p).map(([p]) => p)
  const alias = new Set(aliasPaths())
  const notAlias = moving.filter((p) => !alias.has(p))
  assert.deepEqual(notAlias.sort(), ['/catalog', '/quality'], 'only /quality (tab root Checks, no redirect in the plan) and /catalog (the explorer moved to /context-catalog; shell.js legacyRedirect and the App.jsx catalog redirects carry it) move without an alias')
})

test('aliases: every old path is a real page today and stays in PAGE_NAMES (Ctrl+K)', () => {
  for (const [f] of ROUTE_ALIASES) { assert.ok(baseline.pages[f], `${f} is not a routed page`); assert.ok(PAGE_NAMES[f], `${f} left PAGE_NAMES`) }
  for (const p of [...UNCHANGED_PATHS, ...KEPT_PATHS]) assert.ok(baseline.pages[p], p)
})

test('resolveAlias: every old path lands on its new tab', () => {
  for (const [f, t, h] of ROUTE_ALIASES) assert.equal(resolveAlias(f), `${t}${h ? `#${h}` : ''}`, f)
})

test('resolveAlias: query kept, old hash kept, table hash only when the old url had none', () => {
  assert.equal(resolveAlias('/budget', '?range=7d', '#top'), '/cost/limits?range=7d#top')
  assert.equal(resolveAlias('/insights', '?range=7d'), '/?range=7d#suggestions')
  assert.equal(resolveAlias('/insights', '', '#weekly'), '/#weekly')
  assert.equal(resolveAlias('/compliance', 'a=1&b=2'), '/settings/audit/compliance?a=1&b=2')
  assert.equal(resolveAlias('/budget', '?', '#'), '/cost/limits')
})

test('resolveAlias: the /w/:ws variants, trailing slash, no alias for other paths', () => {
  assert.equal(resolveAlias('/w/ws_a/budget', '?x=1', '#h'), '/w/ws_a/cost/limits?x=1#h')
  assert.equal(resolveAlias('/w/ws_a/insights'), '/w/ws_a#suggestions')
  assert.equal(resolveAlias('/w/ws_a/anomalies/'), '/w/ws_a/incidents/feed')
  assert.equal(resolveAlias('/rogue/'), '/incidents/agent')
  for (const p of ['/runs', '/budget/extra', '/debug/setup', '/w/ws_a/debug/setup', '/traces', '/classic/trace', '/w/ws_a', '/', '', null, undefined, '/admin/audit'])
    assert.equal(resolveAlias(p), null, String(p))
  for (const [f] of ROUTE_ALIASES) assert.notEqual(resolveAlias(`/w/ws1${f}`), null, f)
})

import { WIRED_ALIASES, POST_PLAN_ALIASES } from './routeAliases.js'

test('wired aliases are a subset of the table and `live` limits what resolves', () => {
  for (const p of WIRED_ALIASES) assert.ok([...aliasPaths(), ...POST_PLAN_ALIASES.map(([f]) => f)].includes(p), p)
  assert.equal(resolveAlias('/dictionary', '', '', ['/budget']), null) // `live` limits what resolves (all are wired after step 9)
  assert.equal(WIRED_ALIASES.length, 31) // the plan's 23 plus /approvals (a Safety tab since step 9), /system-map (page removed, opens the Overview) and the six old /quality/<offline tab> URLs (Offline evaluation became its own page)
  assert.equal(resolveAlias('/anomalies', '?run=1', '', WIRED_ALIASES), '/incidents/feed?run=1')
  assert.equal(resolveAlias('/w/ws1/rogue', '', '#x', WIRED_ALIASES), '/w/ws1/incidents/agent#x')
  assert.equal(resolveAlias('/debugger', '', '', WIRED_ALIASES), '/debug/step')
  assert.equal(resolveAlias('/system-map', '?x=1', '', WIRED_ALIASES), '/?x=1')
  assert.equal(resolveAlias('/w/ws1/system-map', '', '', WIRED_ALIASES), '/w/ws1')
  assert.equal(resolveAlias('/ab-compare', '', '', WIRED_ALIASES), '/offline-eval/runs')
  assert.equal(resolveAlias('/evaluation', '?mode=experiment', '', WIRED_ALIASES), '/quality/results?mode=experiment')
})

import { routesOf } from '../../scripts/ia-harvest.mjs'
import { fileURLToPath } from 'node:url'

test('every wired alias lands on a route App.jsx registers, and its old path is still a registered route (so the redirect runs)', () => {
  const routes = new Set(routesOf(fileURLToPath(new URL('..', import.meta.url))).map((r) => r.path))
  for (const old of WIRED_ALIASES) {
    const to = resolveAlias(old, '', '', WIRED_ALIASES).split(/[?#]/)[0]
    assert.ok(routes.has(to), `${old} -> ${to} is not a route`)
    assert.ok(routes.has(old), `${old} is no longer routed: its redirect would 404`)
  }
})

// E1: the vocabulary aliases and the whole redirect table, against the routes App.jsx declares
const APP = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')
const declared = new Set([...APP.matchAll(/\['([a-z0-9/:-]+)', </g)].map((m) => `/${m[1]}`).concat([...APP.matchAll(/<Route path="\/?([^"]*)"/g)].map((m) => `/${m[1].replace(/^\//, '')}`)))
const accountRoute = (p) => declared.has(p.replace(/^\/account/, '')) || declared.has(p)

test('alias table (E1): the vocabulary URLs redirect to the kept routes of the renamed pages, with query and hash', () => {
  assert.deepEqual(VOCAB_ALIASES.map(([f, t]) => [f, t]), [['/account/capmesh', '/account/capabilities'], ['/account/collections', '/account/catalogs'], ['/account/data-connectors', '/account/connectors']])
  assert.equal(resolveAlias('/account/capmesh', '?x=1', '#a'), '/account/capabilities?x=1#a')
  assert.equal(resolveAlias('/account/collections/'), '/account/catalogs')
  assert.equal(resolveAlias('/account/data-connectors'), '/account/connectors')
  assert.equal(resolveAlias('/account/catalogs'), null, 'the real route is not an alias')
  for (const [f] of VOCAB_ALIASES) assert.ok(accountRoute(f), `${f} has a route in App.jsx`)
})

test('alias table (E1): every alias of every table points at a route the app declares, none chains, none loops, old paths stay findable', () => {
  const all = [...ROUTE_ALIASES, ...POST_PLAN_ALIASES, ...VOCAB_ALIASES]
  const from = new Set(all.map(([f]) => f))
  assert.equal(from.size, all.length, 'an old path is in one table once')
  for (const [f, t] of all) {
    assert.ok(!from.has(t), `${f} -> ${t} chains`)
    assert.notEqual(f, t)
    assert.ok(declared.has(t) || accountRoute(t) || t === '/', `${f} -> ${t} is not a route of App.jsx`)
    assert.ok(declared.has(f) || accountRoute(f), `the old path ${f} still has a route (so a bookmark lands on the redirect)`)
  }
  for (const [f] of ROUTE_ALIASES) assert.ok(PAGE_NAMES[f], `${f} stays in the page search (Ctrl+K)`)
})
