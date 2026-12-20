// Task readiness R5 (pure helpers): chip naming and tooltip, the filter, per-version rows, the spend line kept apart
// from agent spend, and the settings panel model (tighten-only above the admin minimum).
import test from 'node:test'
import assert from 'node:assert/strict'
import { chipOf, chipTitle, filterByReadiness, versionRows, spendLine, settingsModel, settingsBody, CHIP_LABEL } from './readiness.js'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

test('chip and tooltip: honest wording, cost, latency, wait', () => {
  assert.equal(chipOf({ chip: 'late' }), 'late')
  assert.equal(chipOf({ chip: 'bogus' }), null)
  assert.equal(chipOf(null), null)
  assert.deepEqual(Object.values(CHIP_LABEL), ['Ready', 'Clarify?', 'Late', 'Unavailable'])
  const t = chipTitle({ chip: 'clarify', cost_usd: 0.0123, latency_ms: 1500, wait_ms: 0, version_seq: 2 })
  assert.match(t, /finding, not a stop/)
  assert.match(t, /version 2/)
  assert.match(t, /evaluator cost \$0\.01 · latency 1\.5 s · wait 0 ms/)
  assert.match(chipTitle({ chip: 'late' }), /agent had already started/)
  assert.ok(!/blocked|prevented|stopped/i.test(chipTitle({ chip: 'clarify' }) + chipTitle({ chip: 'late' })))
  assert.equal(chipTitle({ chip: null }), '')
})

test('filter by chip, and runs without one', () => {
  const runs = [{ id: 1, readiness: { chip: 'ready' } }, { id: 2, readiness: { chip: 'late' } }, { id: 3, readiness: null }]
  assert.deepEqual(filterByReadiness(runs, '').map((r) => r.id), [1, 2, 3])
  assert.deepEqual(filterByReadiness(runs, 'late').map((r) => r.id), [2])
  assert.deepEqual(filterByReadiness(runs, 'none').map((r) => r.id), [3])
})

test('version rows: obsolete is never current, questions kept as text', () => {
  const rows = versionRows([
    { time: 't2', version_seq: 2, mode: 'warn', status: 'obsolete', chip: null, questions: [] },
    { time: 't1', version_seq: 1, mode: 'warn', status: 'late', chip: 'late', verdict: 'needs_clarification',
      reason_codes: ['target_unspecified'], questions: ['Which db?', 7], questions_state: 'shown', question_count: 2, cost_usd: 0, latency_ms: 40, agent_acted: true },
  ])
  assert.equal(rows[0].current, false)
  assert.equal(rows[1].chip, 'late')
  assert.deepEqual(rows[1].questions, ['Which db?'])
  assert.equal(rows[1].acted, 'yes')
  assert.equal(rows[0].acted, 'unknown')
  assert.equal(rows[1].mode, 'Warn (async)')
  assert.deepEqual(versionRows(undefined), [])
})

test('questions: shown, withheld, sealed and encrypted states', () => {
  const [shown, withheld, sealed, enc] = versionRows([
    { questions: ['Which db?'], questions_state: 'shown', question_count: 1 },
    { questions: [], questions_state: 'withheld', question_count: 2 },
    { questions: [], questions_state: 'sealed', question_count: 1 },
    { questions: [], questions_state: 'encrypted', question_count: 1 },
  ])
  assert.equal(shown.questionsText, 'Which db?')
  assert.equal(withheld.questionsText, '2 questions withheld (needs the content permission)')
  assert.equal(sealed.questionsText, '1 question sealed (Sealed privacy mode)')
  assert.equal(enc.questionsText, '1 question encrypted, not shown here')
  assert.equal(versionRows([{ questions: [], questions_state: 'shown', question_count: 0 }])[0].questionsText, '-')
})

test('spend line: evaluator spend apart from agent spend, empty when nothing ran', () => {
  assert.equal(spendLine(null), '')
  assert.equal(spendLine({ counts: { ready: 0 }, evaluator: { calls: 0 } }), '')
  const s = spendLine({ counts: { ready: 3, clarify: 1, late: 1, unavailable: 0 },
    evaluator: { calls: 4, cost_usd: 0.05, input_tokens: 1000, output_tokens: 200 } })
  assert.equal(s, 'Readiness evaluator: 4 calls, $0.05, 1,200 tokens (not included in agent spend) · 2 of 5 assessments flagged')
  assert.match(spendLine({ counts: { ready: 1 }, evaluator: { calls: 1, cost_usd: 0 } }, { filtered: true }), /Not filtered by client$/)
})

test('settings model: minimum locks weaker modes, alias named, save body', () => {
  const view = { install: { mode: 'warn', minimum: 'local', alias: 'shadow' }, override: {},
    effective: { mode: 'warn', scope: 'install' } }
  const m = settingsModel(view)
  assert.equal(m.install, 'Warn (async) (configured as "shadow")')
  assert.equal(m.minimum, 'Local checks')
  assert.deepEqual(m.choices.filter((c) => c.disabled).map((c) => c.value), ['off'])
  assert.equal(m.scope, 'install default')
  assert.equal(settingsModel({ ...view, effective: { mode: 'local', scope: 'minimum' } }).scope, 'raised to the admin minimum')
  assert.deepEqual(settingsBody('', view), { body: {} })
  assert.deepEqual(settingsBody('review', view), { body: { mode: 'review' } })
  assert.match(settingsBody('off', view).error, /minimum is Local checks/)
  assert.equal(settingsModel(null), null)
})

// ── render: the chip, the filter, the per-version list (react-dom/server over an esbuild bundle) ──

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))
const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ReadinessChip, ReadinessFilter, ReadinessVersions } from ${p('components', 'ds', 'Readiness.jsx')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const out = {
  chip: R(<ReadinessChip readiness={{ chip: 'late', cost_usd: 0.02, latency_ms: 900, wait_ms: 0 }} />),
  none: R(<ReadinessChip readiness={{ chip: null }} />),
  filter: R(<ReadinessFilter value="late" onChange={() => {}} />),
  versions: R(<ReadinessVersions list={[{ time: '2026-11-09T10:00:00Z', version_seq: 2, mode: 'warn', status: 'obsolete', chip: null },
    { time: '2026-11-09T09:59:00Z', version_seq: 1, mode: 'warn', status: 'late', chip: 'late', verdict: 'needs_clarification',
      reason_codes: ['target_unspecified'], questions: ['Which database?'], questions_state: 'shown', question_count: 1, cost_usd: 0.02, latency_ms: 900, agent_acted: true }]} />),
  withheld: R(<ReadinessVersions list={[{ time: '2026-11-09T09:59:00Z', version_seq: 1, mode: 'warn', status: 'done', chip: 'clarify', questions: [], questions_state: 'withheld', question_count: 1 }]} />),
  empty: R(<ReadinessVersions list={[]} />),
}
console.log('@@' + JSON.stringify(out))
`

test('render the chip, the filter and the per-version list', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-rdy-'))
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
  assert.ok(out.chip.includes('data-chip="late"') && out.chip.includes('>Late<') && out.chip.includes('aria-label="Readiness: Late"'))
  assert.ok(out.chip.includes('agent had already started') && out.chip.includes('evaluator cost $0.02'))
  assert.equal(out.none, '')
  assert.ok(out.filter.includes('data-testid="readiness-filter"') && out.filter.includes('Not assessed') && out.filter.includes('Clarify?'))
  assert.ok(out.versions.includes('data-testid="readiness-versions"') && out.versions.includes('Which database?'))
  assert.ok(out.withheld.includes('1 question withheld') && out.withheld.includes('data-questions="withheld"'))
  assert.ok(out.versions.includes('data-status="obsolete"') && out.versions.includes('>obsolete<'))
  assert.ok(out.versions.includes('target_unspecified') && out.versions.includes('>yes<'))
  assert.ok(!/undefined|NaN|\bnull\b/.test(out.versions + out.chip))
  assert.ok(out.empty.includes('readiness-versions-empty'))
  assert.ok(!/text-\[(8|9|10|11)px\]/.test(out.chip + out.filter + out.versions), 'no tiny text')
})