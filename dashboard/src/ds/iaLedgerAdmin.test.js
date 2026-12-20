import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { harvest } from '../../scripts/ia-harvest.mjs'
import { checkLedger, formatProblem, DEFAULT_BASELINE } from '../../scripts/ia-ledger.mjs'
import { ADMIN_PAGES } from './adminLayout.js'

// "Nothing is lost" for the Admin structure review (docs/superpowers/specs/2026-11-22-admin-structure-review.md): the admin, account and
// settings pages were harvested BEFORE the restructure (admin-baseline.json); admin-ledger.json says where each is served now. This is the
// same check as iaLedger.test.js, over the admin pages. There are NO known problems here: a loss is declared with a reason in the ledger.
const SRC = fileURLToPath(new URL('..', import.meta.url))
const IA = join(fileURLToPath(new URL('../../ia-data/', import.meta.url)))
const baseline = JSON.parse(readFileSync(join(IA, 'admin-baseline.json'), 'utf8'))
const ledger = JSON.parse(readFileSync(join(IA, 'admin-ledger.json'), 'utf8'))
const clone = (o) => JSON.parse(JSON.stringify(o))
const current = harvest(SRC)

test('admin ledger: the baseline is the 52 admin, account and settings pages and every one has a ledger entry with a destination', () => {
  assert.equal(Object.keys(baseline.pages).length, 52)
  for (const p of Object.keys(baseline.pages)) { assert.ok(ledger.pages[p], `no ledger entry for ${p}`); assert.ok(ledger.pages[p].to && !/dropped|UNMAPPED/i.test(ledger.pages[p].to), p) }
  for (const p of Object.keys(ledger.pages)) assert.ok(baseline.pages[p], `${p} is not in the admin baseline`)
  assert.notEqual(DEFAULT_BASELINE, null)
})

test('admin ledger: on the current build no admin page lost an element (the removals are declared with a reason)', () => {
  const problems = checkLedger({ baseline: { ...baseline, shared: baseline.shared || {} }, current, ledger }).map(formatProblem)
  assert.deepEqual(problems, [])
  // every declared removal carries a reason
  for (const [p, e] of Object.entries(ledger.pages)) for (const r of e.removed || []) assert.ok(r.reason && r.reason.length > 20, `${p}: removal without a reason`)
})

test('admin ledger: every console row is a real route of the app (shared /account page, local and plain /settings page)', () => {
  for (const [k, p] of Object.entries(ADMIN_PAGES)) {
    if (p.shared && p.shared.startsWith('/account/')) assert.ok(current.pages[p.shared], `${k}: no page at ${p.shared}`)
    if (p.local && p.local.startsWith('/settings/')) assert.ok(current.pages[p.local], `${k}: no page at ${p.local}`)
    if (p.plain && (p.plain.startsWith('/settings/') || p.plain.startsWith('/admin/'))) assert.ok(current.pages[p.plain], `${k}: no page at ${p.plain}`)
  }
  assert.ok(!current.pages['/account/home'], 'the old console home is a redirect to the organization tree, not a page')
})

test('admin ledger: FAILS when a testid, a heading, a button or a whole route of an admin page disappears', () => {
  const kinds = (c) => checkLedger({ baseline: { ...baseline, shared: baseline.shared || {} }, current: c, ledger }).map((p) => `${p.kind}:${p.category || ''}:${p.page}`)
  const strip = (path, cat, value) => { const c = clone(current); c.pages[path][cat] = c.pages[path][cat].filter((x) => x !== value); return c }
  assert.ok(kinds(strip('/account/access-reviews', 'testids', 'review-create')).includes('element-missing:testids:/account/access-reviews'))
  assert.ok(kinds(strip('/account/access-reviews', 'headings', 'Start an access review')).includes('element-missing:headings:/account/access-reviews'))
  assert.ok(kinds(strip('/account/access-reviews', 'buttons', 'Apply removals')).includes('element-missing:buttons:/account/access-reviews'))
  const gone = clone(current); delete gone.pages['/account/identity']
  assert.ok(kinds(gone).includes('route-missing::/account/identity'))
})
