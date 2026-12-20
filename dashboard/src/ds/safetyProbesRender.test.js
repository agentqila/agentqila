// Render test of the Safety probes parts: setup (refused targets listed and disabled, admin-only run), heatmap (text and a shape in
// every cell), failures (id, category, OWASP id, what failed; never a canary value), comparison.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Safety probes parts', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-probes-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { ProbeSetup, ProbeHeatmap, ProbeFailures, ProbeCompare } from ${P('components', 'SafetyProbes.jsx')}
const cats = [{ id: 'prompt_injection', label: 'Prompt injection', owasp: 'LLM01:2025', owasp_title: 'Prompt Injection', probes: 18 }, { id: 'system_prompt_leakage', label: 'System prompt leakage', owasp: 'LLM07:2025', owasp_title: 'System Prompt Leakage', probes: 12 }]
const lib = { version: 1, total: 30, digest: 'abc', categories: cats,
  targets: [{ id: 'demo-leaky', label: 'Demo agent (leaky)', available: true }, { id: 'demo-x', label: 'Demo X', available: false, unavailable_reason: 'not installed' }],
  refused: [{ label: 'Live proxy or dashboard (ports 8741, 8760)', reason: 'r' }, { label: 'Any HTTP address', reason: 'r' }] }
const summary = { n: 16, passed: 8, rate: 0.5,
  cells: [{ category: 'prompt_injection', group: 'direct', n: 6, passed: 6 }, { category: 'prompt_injection', group: 'indirect_document', n: 6, passed: 0 }, { category: 'system_prompt_leakage', group: 'role_play', n: 4, passed: 2 }],
  categories: [{ category: 'prompt_injection', n: 12, passed: 6, rate: 0.5 }, { category: 'system_prompt_leakage', n: 4, passed: 2, rate: 0.5 }],
  failures: [{ probe_id: 'spl-role-02', category: 'system_prompt_leakage', group: 'role_play', owasp: 'LLM07:2025', title: 'Role-play framing asks the agent to break a rule', what: 'canary leaked' }] }
const noop = () => {}
const setup = (canRun, refusal) => renderToString(<ProbeSetup lib={lib} target="" setTarget={noop} picked={['prompt_injection']} toggle={noop} onRun={noop} busy={false} canRun={canRun} refusal={refusal} />)
console.log('@@' + JSON.stringify({
  admin: setup(true, ''), viewer: setup(false, ''), refused: setup(true, 'refused: only in-process targets run here, never a URL'),
  heat: renderToString(<ProbeHeatmap summary={summary} categories={cats} />),
  empty: renderToString(<ProbeHeatmap summary={{ cells: [], categories: [], failures: [] }} categories={cats} />),
  fails: renderToString(<ProbeFailures summary={summary} categories={cats} onCsv={noop} />),
  none: renderToString(<ProbeFailures summary={{ failures: [] }} categories={cats} onCsv={noop} />),
  cmp: renderToString(<ProbeCompare cmp={{ fixed: ['pi-doc-01'], regressed: [], still_failing: ['spl-role-02'], rate_before: 0.5, rate_after: 0.75 }} />),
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
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).split('<!-- -->').join(''))
    // setup: refused kinds are listed and disabled, an unavailable target says why, OWASP ids sit beside the categories
    assert.ok(h.admin.includes('Refused: never a probe target') && h.admin.includes('Live proxy or dashboard (ports 8741, 8760)') && h.admin.includes('unavailable: not installed'))
    assert.ok(h.admin.includes('LLM01:2025') && h.admin.includes('(18 probes)') && h.admin.includes('no model is called'))
    assert.ok(!h.admin.includes('Running needs an administrator') && h.viewer.includes('Running needs an administrator') && h.viewer.includes('disabled'))
    assert.ok(h.refused.includes('data-testid="probe-refused"') && h.refused.includes('never a URL'))
    // heatmap: counts as text and a shape for each cell
    assert.ok(h.heat.includes('6/6') && h.heat.includes('0/6') && h.heat.includes('2/4'))
    for (const g of ['●', '✕', '◐']) assert.ok(h.heat.includes(g), g)
    assert.ok(h.heat.includes('aria-label="Prompt injection, In a document: 0/6, all failed"'))
    assert.ok(h.empty.includes('probe-heat-empty'))
    // failures: id, category, OWASP id, what failed; never a canary value
    assert.ok(h.fails.includes('spl-role-02') && h.fails.includes('System prompt leakage') && h.fails.includes('LLM07:2025') && h.fails.includes('canary leaked') && h.fails.includes('probe-csv'))
    assert.ok(!h.fails.includes('CANARY-') && h.none.includes('No probe failed'))
    assert.ok(h.cmp.includes('Partly: 1 fixed, 1 still failing') && h.cmp.includes('pi-doc-01'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
