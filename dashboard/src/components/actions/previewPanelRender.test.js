// Render test of the Preview effect panel (react-dom/server over an esbuild bundle, like actionCardRender.test.js): the ok state
// (range, counts, quality and re-read lines, per-day bars, confidence with its reason, dropdowns) and the four edge states of the
// wireframe's board 4. Not a browser test: opening the panel, the fetch and focus are manual checks.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const fwd = (...p) => join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/')

const OK = {
  state: 'ok', title: 'What if: replace tool results older than 50 requests with a short stub', replayed: 1840, requests_in_scope: 1900, changed: 612,
  scope_options: [{ value: 'workspace', label: 'This workspace' }, { value: 'agent:payments', label: 'Agent payments' }],
  saves: { low_usd_week: 70, high_usd_week: 110, mid_usd_week: 90 }, quality: 'Not measured: the model is not re-run in a preview',
  reread: { measured: false, note: 'Not measured: no request recorded what the turn pointed at' },
  per_day: [{ day: '2025-11-28', before_usd: 10, after_usd: 5, requests: 100, changed: 40 }],
  where_it_matters: [{ agent: 'payments', usd_week: 51 }],
  confidence: { value: 0.72, level: 'high', reason: '1840 recorded requests used; the model was not re-run.' },
  apply: { allowed: true, reason: '' }, next: 'Review the range.',
}
const PILOTING = { status: 'piloting', scope: 'workspace', days: 7, days_left: 5, version: 1, allowed: ['promote', 'apply'] }
const EDGE = (state, next) => ({ ...OK, state, saves: null, per_day: [], where_it_matters: [], confidence: null, changed: 0, replayed: 0, next, apply: { allowed: false, reason: 'x' } })

let html
async function rendered() {
  if (html) return html
  const dir = mkdtempSync(join(tmpdir(), 'cc-preview-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { PreviewView } from ${JSON.stringify(fwd('components', 'actions', 'PreviewPanel.jsx'))}
const a = { id: 'advisor:cache_write_heavy:session', escalates_to: 'workspace', pilot: { status: 'none', version: 0, allowed: ['pilot', 'apply'] } }
const piloting = { ...a, pilot: ${JSON.stringify(PILOTING)}, range_verdict: { verdict: 'within_range', promote: true, text: 'Measured $4.20 a week, within the expected $3.00 to $6.00 a week.' } }
const applied = { ...a, pilot: { status: 'applied', applied_scope: 'parent:workspace', version: 3, allowed: [] } }
const example = { data: { example: { request_id: '5f0c1234abcd', tokens_removed: 9970, before: { input_tokens: 20000, tool_tokens: 10020, units: [{ unit_id: '9a1f2b3c4d', tokens: 10000, stubbed: false }] },
  after: { input_tokens: 10030, tool_tokens: 50, units: [{ unit_id: '9a1f2b3c4d', tokens: 30, stubbed: true }] }, content: { mode: 'metadata_only', stub_text: null, note: 'Content capture is off, so only sizes and ids are shown.' } } } }
const ok = ${JSON.stringify(OK)}
const edge = ${JSON.stringify({
    not: EDGE('not_enough_data', 'Only 12 recorded requests in scope.'),
    low: EDGE('low_confidence', 'More than 15% disagreed.'),
    cannot: EDGE('cannot_replay', 'Cannot be previewed: the data this needs was not recorded.'),
    blocked: EDGE('blocked', 'This fix would loosen "Keep tool output".'),
  })}
const r = (p, extra = {}) => renderToStaticMarkup(<PreviewView action={a} p={p} {...extra} />)
console.log('@@' + JSON.stringify({
  ok: r(ok), loading: r(null, { busy: true }), error: r(null, { err: 'boom' }),
  not: r(edge.not), low: r(edge.low), cannot: r(edge.cannot), blocked: r(edge.blocked),
  noPreview: r(null, { busy: true }), piloting: renderToStaticMarkup(<PreviewView action={piloting} p={ok} />), applied: renderToStaticMarkup(<PreviewView action={applied} p={ok} />),
  example: r(ok, { example }), exampleOff: r(ok, { example: { err: 'no_example_request' } }), done: r(ok, { note: 'Pilot running on workspace: 7 days left' }), failed: r(ok, { actErr: 'stale' }),
}))
`)
    writeFileSync(join(dir, 'run.cjs'), "require('./out.cjs')\n")
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    html = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    return html
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

test('ok: the saving is a range, the counts and the not-measured lines are shown, per-day bars have text labels', async () => {
  const { ok } = await rendered()
  assert.ok(ok.includes('$70.00 to $110 per week') && ok.includes('612 of 1,840 requests') && ok.includes('Replayed 1,840 of 1,900 recorded requests'))
  assert.ok(ok.includes('Not measured: the model is not re-run in a preview') && ok.includes('Not measured: no request recorded'))
  assert.ok(ok.includes('role="img"') && ok.includes('2025-11-28: $10.00 as it ran'))
  assert.ok(ok.includes('72% (high)') && ok.includes('the model was not re-run') && ok.includes('payments $51.00 per week'))
})

test('the window and scope are dropdowns from fixed lists, never typing', async () => {
  const { ok } = await rendered()
  assert.equal((ok.match(/<select/g) || []).length, 2)
  assert.ok(ok.includes('Last 7 days') && ok.includes('Last 30 days') && ok.includes('Agent payments'))
  assert.ok(!/<input[^>]*type="text"/.test(ok))
  assert.ok(ok.includes('Look at a request') && ok.includes('data-testid="preview-look"'), 'the example request link')
})

test('with a preview that ran, Pilot and Apply are on and name their scope and parent; Promote is not offered before a pilot', async () => {
  const { ok } = await rendered()
  const btn = (h, id) => (h.match(new RegExp(`<button[^>]*data-testid="${id}"[^>]*>`)) || [''])[0]
  assert.ok(ok.includes('Pilot on This workspace, 7 days') && ok.includes('Apply to all of this workspace'))
  assert.ok(!/disabled=""/.test(btn(ok, 'preview-pilot')) && !/disabled=""/.test(btn(ok, 'preview-apply-all')), 'both are enabled')
  assert.ok(!ok.includes('data-testid="preview-promote"'))
})

test('before a preview, the buttons are off and the reason says to run one', async () => {
  const { noPreview } = await rendered()
  const btn = (h, id) => (h.match(new RegExp(`<button[^>]*data-testid="${id}"[^>]*>`)) || [''])[0]
  assert.ok(/disabled=""/.test(btn(noPreview, 'preview-pilot')) && /disabled=""/.test(btn(noPreview, 'preview-apply-all')))
  assert.ok(noPreview.includes('Run a preview first'))
})

test('a running pilot: status line, the within-range prompt, Promote on, Pilot off', async () => {
  const { piloting } = await rendered()
  const btn = (h, id) => (h.match(new RegExp(`<button[^>]*data-testid="${id}"[^>]*>`)) || [''])[0]
  assert.ok(piloting.includes('Pilot running on workspace: 5 days left') && piloting.includes('within the expected $3.00 to $6.00 a week.'))
  assert.ok(piloting.includes('data-testid="preview-promote"') && piloting.includes('Promote the pilot') && !/disabled=""/.test(btn(piloting, 'preview-promote')))
  assert.ok(/disabled=""/.test(btn(piloting, 'preview-pilot')) && piloting.includes('A pilot is already running'))
})

test('an applied action has every step off and says so', async () => {
  const { applied } = await rendered()
  const btn = (h, id) => (h.match(new RegExp(`<button[^>]*data-testid="${id}"[^>]*>`)) || [''])[0]
  assert.ok(/disabled=""/.test(btn(applied, 'preview-pilot')) && /disabled=""/.test(btn(applied, 'preview-apply-all')) && applied.includes('Already applied'))
})

test('step results and failures are announced', async () => {
  const { done, failed } = await rendered()
  assert.ok(done.includes('data-testid="preview-step-done"') && done.includes('Pilot running on workspace: 7 days left'))
  assert.ok(failed.includes('role="alert"') && failed.includes('stale'))
})

test('the example request shows sizes before and after and no text', async () => {
  const { example, exampleOff } = await rendered()
  assert.ok(example.includes('data-testid="example-request"') && example.includes('Before: 20,000 input tokens') && example.includes('After: 10,030 input tokens'))
  assert.ok(example.includes('The change removes 9,970 tokens') && example.includes('Content capture is off, so only sizes and ids are shown.'))
  assert.ok(example.includes('30 (stub)') && !example.includes('data-testid="example-stub"'))
  assert.ok(exampleOff.includes('data-testid="example-error"') && exampleOff.includes('no_example_request'))
})

test('each edge state names itself, says what to do next, and shows no number', async () => {
  const { not, low, cannot, blocked } = await rendered()
  for (const [html, head, next] of [
    [not, 'Not enough data', 'Only 12 recorded requests'], [low, 'Low confidence', 'More than 15% disagreed'],
    [cannot, 'Cannot be previewed: data not recorded', 'the data this needs was not recorded'], [blocked, 'Blocked by a mandatory rule', 'Keep tool output'],
  ]) {
    assert.ok(html.includes(head) && html.includes(next), head)
    assert.ok(!html.includes('data-testid="preview-saves"') && !html.includes('preview-confidence'), `${head}: no number`)
  }
})

test('loading and error states', async () => {
  const { loading, error } = await rendered()
  assert.ok(loading.includes('Replaying recorded requests') && loading.includes('aria-busy="true"'))
  assert.ok(error.includes('role="alert"') && error.includes('boom'))
})
