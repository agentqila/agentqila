import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const src = (p) => readFileSync(new URL(`../${p}`, import.meta.url), 'utf8')

test('the quality harness is mounted once on the Offline evaluation page: ABTests owns it, every ABCompare inside the hub drops it', () => {
  const hub = src('pages/hubs/OfflineEvalHub.jsx')
  const uses = hub.match(/<ABCompare\b[^>]*>/g) || []
  assert.ok(uses.length >= 2 && uses.every((u) => u.includes('harness={false}')), uses.join(' | '))
  assert.ok(!hub.includes('QualityHarness'), 'the hub never mounts the harness itself')
  assert.ok(!src('pages/hubs/QualityHub.jsx').includes('ABCompare'), 'Quality no longer carries the compare pages')
  assert.equal((src('pages/ABTests.jsx').match(/<QualityHarness\s*\/>/g) || []).length, 1)
  assert.match(src('pages/ABCompare.jsx'), /ABCompare\(\{ harness = true \}\)/) // the old page, rendered alone, still has its harness
  assert.match(src('pages/ABCompare.jsx'), /\{harness \? <QualityHarness \/> : null\}/)
})

test('Quality keeps the observed tabs; Offline evaluation keeps the six offline pages as tabs, the extras of A/B Compare collapsed under Compare setups', () => {
  const q = src('pages/hubs/QualityHub.jsx')
  for (const c of ['Evaluation', 'Quality', 'Reliability']) assert.ok(q.includes('<' + c + ' />'), c)
  for (const id of ['dashboard', 'checks', 'reliability']) assert.ok(q.includes(`id: '${id}'`), id)
  for (const id of ['overview', 'probes', 'datasets', 'review', 'setups', 'runs']) assert.ok(!q.includes(`id: '${id}'`), `Quality no longer has the ${id} tab`)
  const hub = src('pages/hubs/OfflineEvalHub.jsx')
  for (const c of ['ABTests', 'Datasets', 'SafetyProbes', 'EvalReview', 'EvalFrontDoor']) assert.ok(hub.includes('<' + c), c)
  for (const id of ['overview', 'probes', 'datasets', 'review', 'setups', 'runs']) assert.ok(hub.includes(`id: '${id}'`), id)
  for (const id of ['dashboard', 'checks', 'reliability']) assert.ok(!hub.includes(`id: '${id}'`), id)
  assert.match(hub, /defaultOpen=\{false\} testid="setups-per-source"/)
  assert.match(hub, /Open the same data as/)
})

// ---- Datasets tab: export for DeepEval / Confident AI and the DeepEval run import (task 2b) -------------------------------------

import { exportFormatChoices, importFormatChoices, exportBody, importSummaryRows, importHeadline, exportRefusalText } from './evalInterop.js'

const serverOptions = { export_formats: ['deepeval', 'confident', 'zz_future_format'], import_formats: ['auto', 'deepeval'] }

test('the export format options are the server list: nothing is added, a format the server did not send is refused', () => {
  assert.deepEqual(exportFormatChoices(serverOptions).map(c => c.id), ['deepeval', 'confident', 'zz_future_format'])
  assert.deepEqual(importFormatChoices(serverOptions).map(c => c.id), ['auto', 'deepeval'])
  assert.deepEqual(exportFormatChoices(null), [], 'no list from the server, no options')
  const ok = { format: 'confident', tier: 'metadata', n: '10', hours: '24', client: '', agent: '' }
  assert.ok(exportBody(ok, serverOptions).body)
  assert.match(exportBody({ ...ok, format: 'free text' }, serverOptions).error, /Choose a format/)
  assert.match(exportBody({ ...ok, format: 'ragas' }, serverOptions).error, /Choose a format/)
  assert.ok(exportBody({ ...ok, n: '0' }, serverOptions).error)
})

test('the export request carries no privacy gate: the server derives it', () => {
  const { body } = exportBody({ format: 'confident', tier: 'content', n: '5', hours: '24' }, serverOptions)
  assert.deepEqual(Object.keys(body).sort(), ['agent', 'clients', 'failed_only', 'format', 'hours', 'n', 'tier'])
})

test('a refused content export is explained with the server code', () => {
  assert.match(exportRefusalText({ error: 'content_off' }), /content tier is not available/)
})

test('the import summary shows counts and means, never judge text', () => {
  const s = { run: { run_id: 'r1' }, cases: 2, metrics: [{ metric: 'answer_relevancy', scored: 1, unscored: 1, mean: 0.5 }, { metric: 'toxicity:inverted', scored: 0, unscored: 1, mean: null, inverted: true }], unmapped: ['Brand'], skipped_conversational: 0 }
  assert.deepEqual(importSummaryRows(s).map(r => r.mean), ['0.50', 'no score'])
  assert.match(importHeadline(s), /2 test cases, 2 metrics, 1 not in the catalog/)
})

test('the Datasets tab mounts the export dialog and the DeepEval run upload; their dropdowns read the server lists, not literals', () => {
  const ds = src('components/EvalDatasets.jsx')
  assert.match(ds, /<ExportTracesDialog/)
  assert.match(ds, /<ImportRunDialog/)
  assert.match(ds, /importFormatChoices\(options\.data\)/)
  assert.ok(!/\['auto', 'deepeval', 'ragas'/.test(ds), 'the import format list is not hard-coded')
  const dlg = src('components/EvalInterop.jsx')
  assert.match(dlg, /exportFormatChoices\(o\)/)
  assert.match(dlg, /<select aria-label="Export format"/)
  assert.match(dlg, /type="file"/)
  assert.ok(!/'confident'|"confident"/.test(dlg), 'no format id is a literal in the dialog')
  assert.match(dlg, /\/api\/eval\/export-traces/)
  assert.match(dlg, /\/api\/eval\/import-run/)
  assert.match(src('pages/hubs/OfflineEvalHub.jsx'), /<EvalDatasets \/>/, 'both the Classic and the Modern shell render this hub')
})
