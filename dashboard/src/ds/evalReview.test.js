// Datasets and human review (evaluation v2, E3): the helpers (forms, tier wording, keys, price line) and a render test of the
// dialogs, the review panes and the agreement view (esbuild + renderToString, as accessRender.test.js).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import * as r from './evalReview.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('from traces: the form is checked before it is sent, the tier text is honest about what is kept', () => {
  const ok = { name: 'prod', tier: 'metadata', n: '50', hours: '168', client: 'codex', agent: '', failed_only: true }
  assert.deepEqual(r.fromTracesBody(ok).body, { name: 'prod', tier: 'metadata', n: 50, hours: 168, clients: ['codex'], agent: '', failed_only: true })
  for (const bad of [{ name: '' }, { n: '201' }, { n: '0' }, { n: '2.5' }, { hours: '0' }, { hours: '99999' }, { tier: 'everything' }]) {
    assert.ok(r.fromTracesBody({ ...ok, ...bad }).error, JSON.stringify(bad))
  }
  const off = r.tierChoices({ tiers: { metadata: { allowed: true }, content: { allowed: false, mode: 'metadata', reasons: ['Sealed privacy mode never sends content to a judge, so content judging is not allowed.'] } } })
  assert.equal(off[0].allowed, true); assert.equal(off[1].allowed, false)
  assert.ok(off[0].body.includes('No prompt or answer text is copied') && off[1].body.includes('secrets and personal data replaced first'))
  assert.deepEqual(off[1].reasons, ['Sealed privacy mode never sends content to a judge, so content judging is not allowed.'])
  assert.ok(r.tierChoices(null)[1].reasons[0].includes('judging switch'), 'with no answer the content tier is closed, never open')
  assert.equal(r.tierChoices({ tiers: { content: { allowed: true } } })[1].allowed, true)
  assert.match(r.defaultDatasetName(new Date(Date.UTC(2026, 10, 19, 8, 5))), /^traces-20261119-0805$/)
  const text = r.fromTracesResult({ name: 'prod', added: 3, candidates: 9, sampled: 5, skipped: { already_in_dataset: 2, no_content: 0 } })
  assert.ok(text.includes('Added 3 draft items to prod') && text.includes('2 already in dataset') && !text.includes('no content') && text.includes('need approval'))
})

test('generate: caps, tools, seed; the price line shows cost, cap and what is left, and says when it cannot', () => {
  const f = { name: 'syn', engine: 'template', n: '20', seed: '', description: '', tools: 'check_service_status service\nopen_ticket title', source: '' }
  const ok = r.generateBody(f).body
  assert.equal(ok.n, 20); assert.equal(ok.seed, 1); assert.deepEqual(ok.target.tools, [{ name: 'check_service_status', args: ['service'] }, { name: 'open_ticket', args: ['title'] }])
  assert.ok(r.generateBody({ ...f, n: '51' }).error.includes('50'))
  assert.ok(r.generateBody({ ...f, tools: '' }).error.includes('at least one tool'))
  assert.ok(r.generateBody({ ...f, name: ' ' }).error)
  assert.ok(r.generateBody({ ...f, engine: 'judge_llm', tools: '', description: '' }).error)
  const llm = r.generateBody({ ...f, engine: 'judge_llm', confirm: true, max_usd: '0.25' }, { preview: false }).body
  assert.deepEqual(llm.spend, { confirm: true, max_usd: 0.25 })
  assert.equal(r.generateBody({ ...f, engine: 'judge_llm', confirm: false }).body.spend, undefined)
  assert.equal(r.estimateLine({ engine: 'template' }), 'No cost: the template engine uses no model.')
  const line = r.estimateLine({ engine: 'judge_llm', model: 'claude-haiku-5-5', cap_usd: 0.25, left_today_usd: 0.8, estimate: { calls: 3, estimate_usd: 0.0123 } })
  assert.ok(line.includes('At most $0.0123 for 3 calls to claude-haiku-5-5') && line.includes('capped at $0.2500') && line.includes('$0.8000 left'))
  assert.ok(r.estimateLine({ engine: 'judge_llm', estimate: { calls: 0, estimate_usd: 0 } }).includes('cannot be shown'))
  assert.ok(r.generateResult({ name: 's', added: 10, items: 10, engine: 'judge_llm', spend_usd: 0.004, calls: 1, stopped: 'cap' }).includes('stopped: cap'))
  assert.ok(r.generateResult({ name: 's', added: 4, items: 4, engine: 'template', exhausted: true }).includes('no more distinct cases'))
})

test('review keys: j k move, p f label a pass/fail item, 1-5 label a 1-5 item, a x decide a golden, never the wrong mode', () => {
  assert.deepEqual(r.keyAction('j', { mode: 'label' }), { type: 'next' })
  assert.deepEqual(r.keyAction('K', { mode: 'golden' }), { type: 'prev' })
  assert.deepEqual(r.keyAction('p', { mode: 'label', kind: 'binary' }), { type: 'label', value: 1 })
  assert.deepEqual(r.keyAction('f', { mode: 'label', kind: 'binary' }), { type: 'label', value: 0 })
  assert.equal(r.keyAction('3', { mode: 'label', kind: 'binary' }), null)
  assert.deepEqual(r.keyAction('3', { mode: 'label', kind: 'ordinal' }), { type: 'label', value: 3 })
  assert.equal(r.keyAction('p', { mode: 'label', kind: 'ordinal' }), null)
  assert.equal(r.keyAction('6', { mode: 'label', kind: 'ordinal' }), null)
  assert.deepEqual(r.keyAction('a', { mode: 'golden' }), { type: 'approve' })
  assert.deepEqual(r.keyAction('x', { mode: 'golden' }), { type: 'reject' })
  assert.equal(r.keyAction('a', { mode: 'label' }), null)
  assert.equal(r.keyAction('p', { mode: 'golden' }), null)
  assert.equal(r.keyAction('p', { mode: 'disagreements' }), null)
  assert.deepEqual(r.keyAction('s', { mode: 'golden' }), { type: 'skip' })
})

test('progress, refusals, facts and the confusion grid', () => {
  assert.deepEqual(r.progress({ done: 3, total: 12 }), { done: 3, total: 12, pct: 25, text: '3 of 12 reviewed' })
  assert.equal(r.progress(null).text, 'Nothing to review')
  assert.ok(r.refusalText({ error: 'claimed_by_other' }).includes('15 minutes'))
  assert.ok(r.refusalText({ error: 'reason_required' }).includes('one-line reason'))
  assert.equal(r.refusalText(null), 'The request was refused.')
  const facts = r.goldenFacts({ tier: 'metadata', expected_tools: ['a', 'b'], metadata: { outcome: 'failed', input_class: 'small', errors: { failed_steps: 1, classes: ['timeout'] }, plan: { items: 4, completed: 2 } } })
  assert.deepEqual(facts, ['outcome: failed', 'tools in order: a → b', '1 failed step (timeout)', 'plan: 2 of 4 items done', 'input size: small'])
  assert.ok(r.goldenFacts({ tier: 'synthetic', expected_tools: [], metadata: { perturbation: 'ambiguous' } }).join(' ').includes('it should ask first'))
  assert.ok(r.provenanceLine({ provenance: { run_id: 'abcdef123456', sampled_at: '2026-11-19T08:05:00+00:00', sampled_by: 'alice' } }).includes('from run abcdef12'))
  assert.ok(r.provenanceLine({ provenance: { generator: 'judge_llm', model: 'm', version: 'synth-v1', cost_usd: 0.002 } }).includes('generated by judge_llm (m), synth-v1, cost $0.0020'))
  const g = r.confusionGrid([{ judge: 1, human: 0, count: 3 }, { judge: 1, human: 1, count: 9 }], 'binary')
  assert.deepEqual(g.rows[1].cells, [{ human: 0, n: 3 }, { human: 1, n: 9 }]); assert.deepEqual(g.rows[0].cells.map(c => c.n), [0, 0])
  assert.equal(r.confusionGrid([], 'ordinal').labels.length, 5)
  assert.equal(r.labelText('binary', 1), 'pass'); assert.equal(r.labelText('ordinal', 4), '4 of 5')
})

test('render: both dialogs, the three review panes (judge hidden, then revealed) and the agreement view', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-evrev-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { FromTracesDialog, GenerateDialog } from ${P('components', 'EvalDatasetDialogs.jsx')}
import { GoldenPane, LabelPane, DisagreementPane, Reveal, ProgressBar, QueueList } from ${P('components', 'EvalReview.jsx')}
import EvalReviewAgreement from ${P('components', 'EvalReviewAgreement.jsx')}
const noop = () => {}
const optsClosed = { tiers: { metadata: { allowed: true }, content: { allowed: false, mode: 'metadata', reasons: ['Sealed privacy mode never sends content to a judge, so content judging is not allowed.'] } },
  clients: ['agent-demo'], agents: ['triage-agent'], generate: { engines: { template: { allowed: true }, judge_llm: { price_known: true, in_per_mtok: 1, out_per_mtok: 5, model: 'claude-haiku-5-5', provider: 'anthropic', switch_allows_spend: false, key: 'set' } }, cap_usd_day: 1, spent_today_usd: 0.2 } }
const optsOpen = { ...optsClosed, tiers: { metadata: { allowed: true }, content: { allowed: true, reasons: [], mode: 'content' } } }
const optsNoPrice = { ...optsClosed, generate: { ...optsClosed.generate, engines: { ...optsClosed.generate.engines, judge_llm: { price_known: false, key: 'not set' } } } }
const golden = { dataset: 'prod', item_id: 'run-ab12', tier: 'metadata', expected_tools: ['search_runbook', 'query_logs'], provenance: { run_id: 'abcdef123456', sampled_at: '2026-11-19T08:05:00+00:00', sampled_by: 'alice' },
  metadata: { outcome: 'failed', input_class: 'small', errors: { failed_steps: 1, classes: ['timeout'] } }, input_structure: { text_stored: false } }
const cell = { target: 'r1|i1|answer_correctness', run_id: 'r1', item_id: 'i1', metric: 'answer_correctness', kind: 'binary', dataset: 'qa', rubric_version: 1, input: 'What is the refund window?', expected_output: '30 days', output: 'Refunds are accepted within 30 days.' }
const shown = { human: 1, agrees: false, judge: { label: 0, score: 0.2, model: 'claude-haiku-5-5', reason: 'Missed the 30 day limit' } }
const cal = { min_labels: 30, kappa_bar: 0.6, groups: [{ metric: 'answer_correctness', rubric_version: 1, judge_model: 'claude-haiku-5-5', n: 12, kappa: 0.5, raw_agreement: 0.75, status: 'too_few_labels', confusion: [{ judge: 1, human: 1, count: 8 }, { judge: 1, human: 0, count: 3 }, { judge: 0, human: 0, count: 1 }] },
  { metric: 'task_completion', rubric_version: 1, judge_model: 'claude-haiku-5-5', n: 40, kappa: 0.81, raw_agreement: 0.92, status: 'judge_ok', confusion: [] }],
  inter_annotator: [{ metric: 'answer_correctness', n: 6, kappa: 0.7, raw_agreement: 0.83, status: 'too_few_labels' }] }
const worst = { items: [{ run_id: 'r1abcdef', item_id: 'i1', metric: 'answer_correctness', gap: 1, labeller: 'alice', kind: 'binary', human_label: 1, judge_label: 0 }] }
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
console.log('@@' + JSON.stringify({
  traces: R(<FromTracesDialog options={optsClosed} onClose={noop} now={new Date(Date.UTC(2026, 10, 19, 8, 5))} />),
  tracesOpen: R(<FromTracesDialog options={optsOpen} onClose={noop} />),
  gen: R(<GenerateDialog options={optsClosed} onClose={noop} initial={{ form: { engine: 'judge_llm', name: 'syn', tools: 'check_service_status service' }, preview: { engine: 'judge_llm', model: 'claude-haiku-5-5', cap_usd: 0.25, left_today_usd: 0.8, can_run: true, reasons: [], estimate: { calls: 2, estimate_usd: 0.0123 } } }} />),
  genNoPrice: R(<GenerateDialog options={optsNoPrice} onClose={noop} initial={{ form: { engine: 'judge_llm' } }} />),
  golden: R(<GoldenPane item={golden} reviewers={[]} admin={false} onDecide={noop} onSkip={noop} onAssign={noop} />),
  label: R(<LabelPane item={cell} reviewers={[]} admin={false} onSubmit={noop} onSkip={noop} onAssign={noop} shown={null} onNext={noop} />),
  revealed: R(<LabelPane item={cell} reviewers={[]} admin={false} onSubmit={noop} onSkip={noop} onAssign={noop} shown={shown} onNext={noop} />),
  admin: R(<LabelPane item={cell} reviewers={[{ username: 'bob' }]} admin={true} onSubmit={noop} onSkip={noop} onAssign={noop} shown={null} onNext={noop} />),
  dis: R(<DisagreementPane item={{ ...worst.items[0], judge_model: 'claude-haiku-5-5', rubric_version: 1, reason: 'It names the limit', detail: { input: 'Q', output: 'A', judge: { score: 0.2, reason: 'Missed it' } } }} />),
  progress: R(<ProgressBar p={{ done: 4, total: 10 }} />),
  list: R(<QueueList rows={[{ key: 'a', title: 'first', sub: 's1' }, { key: 'b', title: 'second', sub: 's2' }]} selected={1} onPick={noop} empty="none" />),
  agreement: R(<EvalReviewAgreement onReview={noop} calData={cal} worstData={worst} />),
  agreementEmpty: R(<EvalReviewAgreement onReview={noop} calData={{ min_labels: 30, kappa_bar: 0.6, groups: [], inter_annotator: [] }} worstData={{ items: [] }} />),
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    // create from traces: both tiers explained, content closed with the gate's own reason, metadata default
    assert.ok(h.traces.includes('Create dataset from traces') && h.traces.includes('traces-20261119-0805'))
    assert.ok(h.traces.includes('No prompt or answer text is copied') && h.traces.includes('secrets and personal data replaced first'))
    assert.ok(h.traces.includes('Sealed privacy mode never sends content to a judge') && h.traces.includes('not allowed here'))
    assert.match(h.traces, /<input[^>]*value="content"[^>]*disabled=""|<input[^>]*disabled=""[^>]*value="content"/)
    assert.ok(h.traces.includes('agent-demo') && h.traces.includes('triage-agent') && h.traces.includes('Failed runs only') && h.traces.includes('audit-logged'))
    assert.ok(!/<input[^>]*value="content"[^>]*disabled=""/.test(h.tracesOpen) && h.tracesOpen.includes('text, scrubbed'))
    // generate: price and cap shown for the model engine, the explicit spend confirmation, and an unknown price refused up front
    assert.ok(h.gen.includes('Generate cases') && h.gen.includes('At most $0.0123 for 2 calls to claude-haiku-5-5') && h.gen.includes('capped at $0.2500'))
    assert.ok(h.gen.includes('$1 in / $5 out per million tokens') && h.gen.includes('Confirm this spend') && h.gen.includes('costs money') && h.gen.includes('free'))
    assert.ok(h.genNoPrice.includes('price of the judge model is unknown') && h.genNoPrice.includes('judge key is not set'))
    // review panes: the golden says no text is kept; the label pane hides the judge until a label is saved
    assert.ok(h.golden.includes('review-no-text') && h.golden.includes('outcome: failed') && h.golden.includes('search_runbook → query_logs') && h.golden.includes('from run abcdef12'))
    assert.ok(h.golden.includes('Approve (a)') && h.golden.includes('Reject (x)') && !h.golden.includes('Assign to'))
    assert.ok(h.label.includes('judge score hidden') && h.label.includes('What is the refund window?') && h.label.includes('required') && h.label.includes('Pass (p)'))
    assert.ok(!h.label.includes('review-reveal') && !h.label.includes('0.20') && !h.label.includes('Missed the 30 day limit'))
    assert.ok(h.revealed.includes('review-reveal') && h.revealed.includes('The judge differs.') && h.revealed.includes('score 0.20') && h.revealed.includes('Missed the 30 day limit') && !h.revealed.includes('Pass (p)'))
    assert.ok(h.admin.includes('Assign to') && h.admin.includes('bob'))
    assert.ok(h.dis.includes('gap') && h.dis.includes('It names the limit') && h.dis.includes('Missed it'))
    assert.ok(h.progress.includes('4 of 10 reviewed') && h.progress.includes('aria-valuenow="4"'))
    assert.ok(h.list.includes('aria-current="true"') && h.list.indexOf('aria-current') > h.list.indexOf('first'))
    // agreement: too-few-labels and calibrated rows from Rust's status, between people, the worst list linking to the queue, export
    assert.ok(h.agreement.includes('Not yet calibrated: 12 of 30 labels needed') && h.agreement.includes('Calibrated: raw agreement 92%, kappa 0.81 (40 labels)'))
    assert.ok(h.agreement.includes('Between people') && h.agreement.includes('83%') && h.agreement.includes('Open in the review queue') && h.agreement.includes('Export labels (CSV)'))
    assert.ok(h.agreementEmpty.includes('Not yet calibrated: 0 of 30 labels needed') && h.agreementEmpty.includes('No human label differs'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
