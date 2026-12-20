// The Parity badge in the metric picker and the department policy list: text from the catalog field, no numbers when unmeasured,
// the reference text when measured, and "unmeasured" for a catalog row that has no parity field.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('parity badge text in the picker', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-parity-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import Picker from ${P('components', 'ds', 'EvaluationMetricPicker.jsx')}
const row = (id, extra) => ({ id, name: id, category: 'c', description: 'd', requires: ['response'], source: 'custom', status: 'available', implementation: 'x', default_threshold: 0.8, ...extra })
const catalog = [row('a', { parity_status: 'unmeasured', parity_ref: null }), row('b', { parity_status: 'measured', parity_ref: 'run-2026-12-01' }), row('c', {})]
console.log('@@' + JSON.stringify(renderToString(<Picker catalog={catalog} value="{}" onChange={() => {}} label="L" />)))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')] })
    const out = execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8' })
    const html = JSON.parse(out.split('@@')[1])
    const badges = [...html.matchAll(/data-testid="parity-badge"[^>]*>(.*?)<\/span>/g)].map(m => m[1].replace(/<!-- -->/g, ''))
    assert.deepEqual(badges, ['Parity: unmeasured', 'Parity: measured (run-2026-12-01)', 'Parity: unmeasured'])
    assert.ok(!badges.some(b => /\d\.\d/.test(b)))
    assert.ok(!/text-\[(?:[0-9]|1[01])px\]/.test(readFileSync(join(DASH, 'src', 'components', 'ds', 'ParityBadge.jsx'), 'utf8')))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
