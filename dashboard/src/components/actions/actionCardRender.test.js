// Render test of the action card (react-dom/server over an esbuild bundle, like src/ds/a11y.test.js): the pills, the evidence
// links, the one primary button, the closing-loop line and the fixed-set dismissal dropdown. Not a browser test: clicks and
// focus are manual checks.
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

const ACTION = {
  id: 'advisor:cache_loss:cache', kind: 'cache_miss', title: 'Cache keeps expiring', severity: 'medium', phase: 'open',
  owner_scope: 'user', escalates_to: 'workspace', detected_at: 'run:7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e',
  impact: { usd_per_week: 3.5, basis: 'run' }, fix: { type: 'config', target: '/runs/x?tab=advisor', label: 'Open the fix' },
  why: [{ label: 'turn 4 re-wrote the cache', link: '/runs/x?tab=turns&turn=4' }],
  verify: { metric: 'cache rewrite cost', expected: 'down' },
  instances: [{ label: 'run one', link: '/runs/a?tab=advisor' }, { label: 'run two', link: '/runs/b?tab=advisor' }], state: { version: 0 },
}

let html
async function rendered() {
  if (html) return html
  const dir = mkdtempSync(join(tmpdir(), 'cc-action-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ActionCard from ${JSON.stringify(fwd('components', 'actions', 'ActionCard.jsx'))}
const a = ${JSON.stringify(ACTION)}
const r = (el) => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
console.log('@@' + JSON.stringify({
  open: r(<ActionCard action={a} days={{ snooze: 7, verify: 7 }} />),
  compact: r(<ActionCard action={a} days={{ snooze: 7, verify: 7 }} compact />),
  checking: r(<ActionCard action={{ ...a, phase: 'checking' }} days={{ snooze: 7, verify: 7 }} />),
  verified: r(<ActionCard action={{ ...a, phase: 'verified', state: { realised_usd: 12.5 } }} days={{ snooze: 7, verify: 7 }} />),
  escalatedIn: r(<ActionCard action={{ ...a, escalated_in: true, escalated: true }} days={{}} />),
  previewable: r(<ActionCard action={{ ...a, id: 'advisor:cache_write_heavy:session' }} days={{ snooze: 7, verify: 7 }} />),
  backend: r(<ActionCard action={{ ...a, rank: 2, detected_assets: ['Bash', 'web_search'], verify: { ...a.verify, target: { text: 'from 57% to under 5%' } },
    pilot: { status: 'piloting', scope: 'workspace', days: 7, days_left: 4, allowed: ['promote', 'apply'] } }} days={{ snooze: 7, verify: 7 }} />),
  backendCompact: r(<ActionCard action={{ ...a, rank: 2, verify: { ...a.verify, target: { text: 'from 57% to under 5%' } } }} days={{}} compact />),
  previewableCompact: r(<ActionCard action={{ ...a, id: 'advisor:cache_write_heavy:session' }} days={{}} compact />),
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    html = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    return html
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

test('an open card: severity and kind pills, impact, evidence links, owner and detected-in, one primary button, the check line', async () => {
  const { open } = await rendered()
  assert.ok(open.includes('Medium') && open.includes('Cache misses') && open.includes('$3.50 on this run'))
  assert.ok(open.includes('href="/runs/x?tab=turns&amp;turn=4"') && open.includes('turn 4 re-wrote the cache'))
  assert.ok(open.includes('Owner: Personal') && open.includes('Detected in: run 7d1e2f3a'))
  assert.ok(open.includes('Affects 2 runs') && open.includes('<details'))
  assert.equal((open.match(/Open the fix/g) || []).length, 1, 'one primary fix button')
  assert.ok(open.includes('Snooze 7 days') && open.includes('>Dismiss…<') && open.includes('>Escalate<'))
  assert.ok(open.includes('We will check: cache rewrite cost, 7 days after you act. Expected: lower'))
})

test('the card is stacked blocks: header row with impact, a clamped title, a facts block, a divider before the buttons', async () => {
  const { open, backend } = await rendered()
  const at = (h, t) => h.indexOf(t)
  assert.ok(at(open, 'data-testid="action-impact"') < at(open, '<h3') && at(open, '<h3') < at(open, 'data-testid="action-facts"') && at(open, 'data-testid="action-facts"') < at(open, 'data-testid="action-buttons"'))
  assert.ok(open.includes('title="Cache keeps expiring"') && open.includes('-webkit-line-clamp:2') && open.includes('text-sm font-semibold'))
  assert.ok(open.includes('>Owner<') && open.includes('title="Owner: Personal"') && open.includes('title="Detected in: run 7d1e2f3a / run one, run two"'))
  assert.ok(backend.includes('>Expected<') && /border-t border-white\/10[^>]*data-testid="action-buttons"/.test(backend))
})

test('the reason for a dismissal is a fixed list, not typing: the dropdown opens only on demand', async () => {
  const { open } = await rendered()
  assert.ok(!open.includes('<select'), 'closed until Dismiss is pressed')
  assert.ok(!/<input[^>]*type="text"/.test(open) && !open.includes('<textarea'))
})

test('compact (the Overview strip) leaves out the evidence box and the check line, keeps the pills and the primary button', async () => {
  const { compact } = await rendered()
  assert.ok(!compact.includes('data-testid="action-why"') && !compact.includes('We will check'))
  assert.ok(compact.includes('Cache keeps expiring') && compact.includes('Open the fix') && compact.includes('Owner: Personal'))
})

test('the closing flow shows in the card: checking has no buttons, verified says what was saved', async () => {
  const { checking, verified, escalatedIn } = await rendered()
  assert.ok(checking.includes('Checking 7 days') && !checking.includes('data-testid="action-buttons"'))
  assert.ok(verified.includes('Verified: saved $12.50'))
  assert.ok(escalatedIn.includes('Escalated to you') && !escalatedIn.includes('>Escalate<'))
})

test('a previewable action shows Preview effect, and its fix button is disabled with the reason until a preview ran', async () => {
  const { previewable, previewableCompact, open } = await rendered()
  assert.ok(previewable.includes('>Preview effect<') && previewable.includes('Run a preview first'))
  assert.ok(/<button[^>]*disabled=""[^>]*>Open the fix<\/button>/.test(previewable), 'the fix button is disabled')
  assert.ok(!previewable.includes('data-testid="preview-panel"'), 'the panel opens on demand')
  assert.ok(!open.includes('Preview effect') && !open.includes('Run a preview first'), 'other actions are unchanged')
  assert.ok(previewableCompact.includes('>Preview effect<') && previewableCompact.includes('Run a preview first'), 'the Overview strip gates Apply too')
})

test('the card shows the rank, the stored verify target, the real asset names and the pilot line the server sent', async () => {
  const { backend, backendCompact, open } = await rendered()
  assert.ok(backend.includes('data-testid="action-rank"') && backend.includes('#2'))
  assert.ok(backend.includes('data-testid="action-target"') && backend.includes('from 57% to under 5%'))
  assert.ok(backend.includes('Detected in: run 7d1e2f3a / Bash, web_search'))
  assert.ok(backend.includes('data-testid="action-pilot"') && backend.includes('Pilot running on workspace: 4 days left'))
  assert.ok(backend.includes('Expected: from 57% to under 5%'), 'the check line uses the target')
  assert.ok(!open.includes('action-rank') && !open.includes('action-target') && !open.includes('action-pilot'), 'nothing is shown that the server did not send')
  assert.ok(backendCompact.includes('#2') && !backendCompact.includes('action-target'))
})
