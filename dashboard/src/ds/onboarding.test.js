// The Get started checklist: pure helpers, then the server-rendered states of the card and the page (same esbuild render as adminHomeRender.test.js).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { stepTo, ringDash, progressLine, stateWord, stepActions, nextStep, showBanner, GET_STARTED_PATH } from './onboarding.js'
import { navRows } from './adminSetup.js'
import { accountNav } from '../shell.js'

const STEP = (o) => ({ id: 'model', n: 3, short: 'Model', icon: 'DB', title: 'Add a model connection', why: 'Needs a model.', audience: 'admin', page: 'model-connections', path: null, cta: 'Add a model', state: 'todo', source: null, checked: true, ...o })

test('a step links to a console page only when the viewer has that row; a path step always links', () => {
  const rows = navRows(accountNav)
  assert.equal(stepTo(STEP(), rows), '/account/models')
  assert.equal(stepTo(STEP(), navRows([])), null, 'no row, no link')
  assert.equal(stepTo(STEP({ page: null, path: '/connect' }), rows), '/connect')
  assert.equal(stepTo(STEP(), null, { mode: 'shared' }), '/account/models')
  assert.equal(stepTo(STEP({ page: 'nope' }), null, null), null)
  assert.equal(GET_STARTED_PATH, '/account/get-started')
})

test('ring, progress line, state words, actions, next step, banner', () => {
  assert.deepEqual(ringDash(33.4), { dash: '33 67', label: '33 percent done' })
  assert.equal(ringDash(250).dash, '100 0'); assert.equal(ringDash('x').dash, '0 100')
  assert.equal(progressLine({ ok: true, done: 2, skipped: 1, total: 6 }), '2 of 6 done, 1 skipped')
  assert.equal(progressLine({ ok: true, done: 0, skipped: 0, total: 3 }), '0 of 3 done'); assert.equal(progressLine(null), '')
  assert.equal(stateWord(STEP({ state: 'done', source: 'detected' })), 'Done (detected)')
  assert.equal(stateWord(STEP({ state: 'done', source: 'marked' })), 'Done (marked)')
  assert.equal(stateWord(STEP({ state: 'skipped', source: 'marked' })), 'Skipped')
  assert.equal(stateWord(STEP({ checked: false })), 'To do (could not be checked)'); assert.equal(stateWord(STEP()), 'To do')
  assert.deepEqual(stepActions(STEP(), true).map(a => a.action), ['done', 'skip'])
  assert.deepEqual(stepActions(STEP({ state: 'skipped', source: 'marked' }), true).map(a => a.action), ['reset'])
  assert.deepEqual(stepActions(STEP({ state: 'done', source: 'detected' }), true), [], 'a detected step has nothing to undo')
  assert.deepEqual(stepActions(STEP(), false), [], 'no account, nothing can be saved')
  assert.equal(nextStep({ steps: [STEP()], next: 'model' }).id, 'model'); assert.equal(nextStep({ steps: [], next: null }), null)
  assert.equal(showBanner({ ok: true, show_banner: true }), true)
  assert.equal(showBanner({ ok: true, show_banner: false }), false); assert.equal(showBanner(null), false); assert.equal(showBanner({ ok: false, show_banner: true }), false)
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('render: the card, the page with its steps and actions, loading, error, no-account, complete', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-onb-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { OnboardingCard, OnboardingPageView, ProgressRing } from ${P('components', 'ds', 'Onboarding.jsx')}
import { OnboardingBanner } from ${P('components', 'ds', 'Onboarding.jsx')}
const S = (id, n, state, o = {}) => ({ id, n, short: id, icon: 'DB', title: 'Title ' + id, why: 'Why ' + id, audience: 'all', page: null, path: '/runs', cta: 'Go ' + id, state, source: state === 'done' ? 'detected' : null, checked: true, ...o })
const DATA = { ok: true, role: 'admin', steps: [S('account', 1, 'done'), S('agent', 2, 'todo'), S('model', 3, 'skipped', { source: 'marked' }), S('people', 4, 'done', { source: 'marked' })], done: 2, skipped: 1, total: 4, percent: 50, complete: false, dismissed: false, show_banner: true, next: 'agent', can_save: true }
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const out = {
  card: R(<OnboardingCard data={DATA} onAction={noop} />),
  page: R(<OnboardingPageView data={DATA} onAction={noop} />),
  dismissed: R(<OnboardingPageView data={{ ...DATA, dismissed: true }} onAction={noop} />),
  noSave: R(<OnboardingPageView data={{ ...DATA, can_save: false }} onAction={noop} />),
  complete: R(<OnboardingPageView data={{ ...DATA, complete: true, next: null, done: 4, skipped: 0, percent: 100 }} onAction={noop} />),
  loading: R(<OnboardingPageView data={null} loading />),
  error: R(<OnboardingPageView data={null} error="HTTP 500" />),
  actErr: R(<OnboardingPageView data={DATA} onAction={noop} actError="not saved" />),
  banner: R(<OnboardingBanner />),
  ring: R(<ProgressRing percent={50} done={2} total={4} />),
}
console.log('@@' + JSON.stringify(out))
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
    const h = JSON.parse(raw.split(String.fromCharCode(10)).find(l => l.startsWith('@@')).slice(2))
    // the card: ring with a name, progress, the next step, its button, the way to the list, dismiss
    assert.match(h.card, /data-testid="onboarding-card"/); assert.match(h.card, /role="img" aria-label="2 of 4 steps done\. 50 percent done"/)
    assert.match(h.card, /2 of 4 done, 1 skipped/); assert.match(h.card, /Next: <span[^>]*>Title agent/); assert.match(h.card, /href="\/runs"/)
    assert.match(h.card, /href="\/account\/get-started"/); assert.match(h.card, /data-testid="onboarding-dismiss"/)
    // the page: every step, its state in words, mark done / skip only on a to-do step, undo only on a marked or skipped one
    assert.equal((h.page.match(/data-testid="onboarding-step-/g) || []).length, 4)
    assert.match(h.page, /Done \(detected\)/); assert.match(h.page, /Skipped/); assert.match(h.page, /Done \(marked\)/)
    assert.match(h.page, /data-testid="onboarding-done-agent"/); assert.match(h.page, /data-testid="onboarding-skip-agent"/)
    assert.match(h.page, /data-testid="onboarding-reset-model"/); assert.match(h.page, /data-testid="onboarding-reset-people"/)
    assert.doesNotMatch(h.page, /onboarding-reset-account/, 'a detected step has nothing to undo')
    assert.match(h.page, /aria-label="Mark done: Title agent"/); assert.match(h.page, /Hide the Get started card/); assert.match(h.dismissed, /Show the Get started card again/)
    assert.doesNotMatch(h.noSave, /onboarding-done-agent/); assert.match(h.noSave, /cannot be saved/)
    assert.match(h.complete, /You are set up/)
    assert.match(h.loading, /data-testid="onboarding-loading"/); assert.match(h.error, /role="alert"/); assert.match(h.error, /HTTP 500/)
    assert.match(h.actErr, /data-testid="onboarding-act-error"/)
    assert.equal(h.banner, '', 'nothing before the read answers')
    assert.match(h.ring, /aria-label="2 of 4 steps done/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
