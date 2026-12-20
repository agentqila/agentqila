// Run interventions on the Runs page (GET /api/runs/{id}/controls, POST/GET /api/runs/{id}/interventions): the pure
// helpers and a render test of the controls and the history (react-dom/server over an esbuild bundle). Honest wording:
// "progress seen after", "not delivered"; nothing destructive is offered.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { controlsUrl, historyUrl, verdictText, outcomeText, validateMark, postErrorText, mayUse, NEEDS_CONFIG } from './interventions.js'

const R1 = 'aaaaaaaa-0000-0000-0000-000000000001'

test('urls', () => {
  assert.equal(controlsUrl(R1), `/api/runs/${R1}/controls`)
  assert.equal(historyUrl(R1), `/api/runs/${R1}/interventions`)
  assert.equal(controlsUrl('../x'), '')
})

test('verdicts and outcomes in honest words', () => {
  assert.equal(verdictText('progress_seen_after', 600), 'Progress seen after')
  assert.equal(verdictText('run_ended_after', 600), 'Run ended within 10 min')
  assert.equal(verdictText('no_progress_within_window', 600), 'No progress within 10 min')
  assert.equal(verdictText('pending', 600), 'Watching (10 min window)')
  assert.equal(verdictText('weird'), '—')
  assert.equal(outcomeText('sent'), 'Delivered to the workspace channel')
  assert.equal(outcomeText('failed'), 'Not delivered (the channel refused it)')
  assert.equal(outcomeText('timeout'), 'Not delivered (no answer in time)')
  assert.equal(outcomeText('refused_by_outbound_policy'), 'Not delivered (address not allowed)')
  assert.equal(outcomeText('sending'), 'Not delivered (outcome not recorded)')
  assert.equal(outcomeText('recorded'), 'Recorded')
})

test('a mark needs a reason of 1-200 characters and 1-30 days', () => {
  assert.deepEqual(validateMark('long build', 7), {})
  assert.ok(validateMark('', 7).reason)
  assert.ok(validateMark('x'.repeat(201), 7).reason)
  assert.ok(validateMark('x', 0).days && validateMark('x', 31).days && validateMark('x', 'a').days)
})

test('post errors say what happened', () => {
  assert.match(postErrorText(429, { error: 'rate_limited' }), /one notification per run every 10 min/)
  assert.match(postErrorText(502, { outcome: 'failed', message: 'x' }), /Not delivered/)
  assert.match(postErrorText(409, { error: 'duplicate' }), /already recorded/)
  assert.match(postErrorText(409, { error: 'not_supported' }), /no longer offers/)
  assert.match(postErrorText(403, {}), /config/)
  assert.match(postErrorText(503, { error: 'audit_unavailable' }), /audit log/)
})

test('privilege', () => {
  assert.equal(mayUse({ permission: 'config' }, 'operator', ['read', 'write']), false)
  assert.equal(mayUse({ permission: 'config' }, 'admin', null), true)
  assert.equal(mayUse({ permission: 'config' }, 'viewer', ['read', 'config']), true)
  assert.equal(mayUse({ permission: 'read' }, 'viewer', ['read']), true)
  assert.match(NEEDS_CONFIG, /config privilege/)
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))
const CTRL = { run_id: R1, state: 'possibly_stalled', controls: [
  { action: 'notify_owner', label: 'Notify workspace owners', kind: 'post', permission: 'config', rate_limited: false },
  { action: 'mark_expected', label: 'Mark as expected', kind: 'post', permission: 'config', rate_limited: false },
  { action: 'change_budget', label: 'Change budget or policy', kind: 'link', href: '/budget', permission: 'read', rate_limited: false },
] }
const HIST = { run_id: R1, interventions: [
  { id: 2, action: 'notify_owner', actor: 'bob@example.com', reason: '', reason_chars: 0, outcome: 'failed', at: 1, window_s: 600, verdict: 'no_progress_within_window', expired: false, expires_at: null },
  { id: 1, action: 'mark_expected', actor: 'kwahh', reason: 'recorded', reason_chars: 12, outcome: 'recorded', at: 1, window_s: 600, verdict: 'progress_seen_after', expired: true, expires_at: 2 },
] }
const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { RunControlsView, InterventionHistory, MarkForm } from ${p('components', 'ds', 'RunControls.jsx')}
const R = (el) => renderToString(<MemoryRouter initialEntries={['/w/ws_fin/runs']}>{el}</MemoryRouter>)
const CTRL = ${JSON.stringify(CTRL)}
const HIST = ${JSON.stringify(HIST)}
const out = {
  admin: R(<RunControlsView ctrl={CTRL} role="admin" permissions={null} onAct={() => {}} />),
  operator: R(<RunControlsView ctrl={CTRL} role="operator" permissions={['read', 'write']} onAct={() => {}} />),
  limited: R(<RunControlsView ctrl={{ ...CTRL, controls: [{ ...CTRL.controls[0], rate_limited: true }] }} role="admin" permissions={null} onAct={() => {}} />),
  none: R(<RunControlsView ctrl={{ run_id: '${R1}', state: 'running', controls: [] }} role="admin" permissions={null} onAct={() => {}} />),
  history: R(<InterventionHistory d={HIST} />),
  historyEmpty: R(<InterventionHistory d={{ interventions: [] }} />),
  held: R(<RunControlsView ctrl={{ run_id: '${R1}', state: 'waiting_approval', controls: [{ action: 'review_held', label: 'Review held request', kind: 'link', href: '/debug?held=h7', permission: 'read' }] }} role="admin" permissions={null} onAct={() => {}} />),
  formEmpty: R(<MarkForm reason="" days={7} setReason={() => {}} setDays={() => {}} />),
}
console.log('@@' + JSON.stringify(out))
`

test('render the controls and the history', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-iv-'))
  let out
  try {
    writeFileSync(join(dir, 'entry.jsx'), ENTRY)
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 1 << 26 })
    out = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  const a = out.admin
  assert.ok(a.includes('data-testid="run-controls"') && a.includes('Notify workspace owners') && a.includes('Mark as expected'))
  assert.ok(a.includes('data-testid="entity-link"') && a.includes('href="/w/ws_fin/budget"') && a.includes('Change budget or policy'))
  assert.ok(!/<button[^>]*disabled[^>]*>Notify/.test(a))
  assert.ok(!/kill|cancel run|stop run/i.test(a))
  const o = out.operator
  assert.ok(/<button[^>]*disabled[^>]*>Notify workspace owners/.test(o) && o.includes('Needs the config privilege'))
  assert.ok(/<button[^>]*disabled[^>]*>Notify/.test(out.limited) && out.limited.includes('one notification per run every 10 min'))
  assert.ok(out.none.includes('No action is offered for this run'))
  const h = out.history
  assert.ok(h.includes('data-testid="intervention-history"') && h.includes('Not delivered (the channel refused it)'))
  assert.ok(h.includes('No progress within 10 min') && h.includes('Progress seen after') && h.includes('Expired'))
  assert.ok(h.includes('reason recorded (12 characters)') && h.includes('bob@example.com'))
  assert.ok(out.historyEmpty.includes('No intervention on this run yet'))
  assert.ok(out.held.includes('href="/w/ws_fin/debug?held=h7"') && out.held.includes('Review held request'))
  assert.ok(out.formEmpty.includes('role="status"') && out.formEmpty.includes('0/200') && out.formEmpty.includes('id="mark-reason-status"'))
  assert.ok(!/undefined|NaN|\bnull\b/.test(a + o + h))
  assert.ok(!/text-\[(9|10|11)px\]/.test(a + o + h), 'no tiny text')
})

import { readFileSync } from 'node:fs'
import { markFormState } from './interventions.js'

test('the mark form says what is wrong while typing', () => {
  assert.deepEqual(markFormState('', 7), { valid: false, counter: '0/200', message: 'Say why this run is expected to be quiet.' })
  assert.equal(markFormState('   ', 7).valid, false)
  assert.equal(markFormState('long build', 7).counter, '10/200')
  assert.deepEqual(markFormState('long build', 7), { valid: true, counter: '10/200', message: '' })
  assert.equal(markFormState('x', 40).message, 'Between 1 and 30 days.')
})

test('closing a dialog forgets the form; Cancel takes the first focus; the held link is covered', () => {
  const src = readFileSync(new URL('../components/ds/RunControls.jsx', import.meta.url), 'utf8')
  const close = src.slice(src.indexOf('const close = '), src.indexOf('const confirmMark'))
  assert.match(close, /setReason\(''\)/)
  assert.match(close, /setDays\(7\)/)
  assert.match(src, /confirmDisabled=\{!form\.valid\}/)
  assert.match(src, /aria-describedby="mark-reason-status"/)
  assert.ok(!src.includes("split('held=')"), 'the held id is read from the link query, not by string splitting')
  const dlg = readFileSync(new URL('../components/ds/ConfirmDialog.jsx', import.meta.url), 'utf8')
  assert.match(dlg, /<button type="button" data-autofocus onClick=\{\(\) => onClose && onClose\(\)\}[^>]*>Cancel</)
  assert.match(dlg, /disabled=\{busy \|\| confirmDisabled\}/)
})
