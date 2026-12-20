// The Get started page: every step is one card of the same structure (title, one chip, one action row pinned to the bottom), and the
// explanation lives in the info popover, not in the card body.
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
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('get started: equal cards, info text in the popover, progress bar', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-ob-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { OnboardingPageView } from ${P('components', 'ds', 'Onboarding.jsx')}
const why = 'A very long explanation of why this step matters and what it does, for the popover only.'
const step = (id, n, state) => ({ id, n, title: 'Step ' + id, why: why + ' ' + id, icon: 'home', state, source: state === 'done' ? 'detected' : '', checked: true, cta: 'Open', to: '/account' })
const data = { ok: true, role: 'admin', can_save: true, done: 1, total: 3, percent: 33, next: 'b', dismissed: false, complete: false, steps: [step('a', 1, 'done'), step('b', 2, 'todo'), step('c', 3, 'todo')] }
const html = renderToString(<MemoryRouter><OnboardingPageView data={data} onAction={() => {}} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ html }))
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const { html } = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(html.includes('data-testid="onboarding-grid"') && html.includes('repeat(auto-fill,minmax(260px,1fr))'))
    assert.ok(html.includes('role="progressbar"') && html.includes('1 of 3 done'))
    for (const id of ['a', 'b', 'c']) {
      assert.ok(html.includes(`data-testid="onboarding-step-${id}"`) && html.includes(`data-testid="onboarding-chip-${id}"`) && html.includes(`data-testid="onboarding-actions-${id}"`), id)
      assert.ok(html.includes(`data-testid="onboarding-info-${id}"`), 'info tip ' + id)
    }
    assert.equal((html.match(/h-full min-h-\[168px\]/g) || []).length, 3, 'every card has the same size classes')
    assert.equal((html.match(/mt-auto/g) || []).length, 3, 'the actions are pinned to the bottom of every card')
    // the explanation appears once per step, inside the tooltip, never as a paragraph of the card
    assert.equal((html.match(/A very long explanation/g) || []).length, 3)
    assert.ok(!/<p[^>]*>[^<]*A very long explanation/.test(html))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
