// Verbosity budget (owner feedback 2026-11-12: explanations go in an info tooltip, the page shows title, one line, data and controls).
// (i) InfoTip is an accessible tooltip; (ii) per touched file the visible explanatory words stay under a bound and the moved text
// sits inside an <InfoTip>; (iii) the must-stay-visible text (errors, warnings, empty states) is still outside any tooltip.
// Word counts come from scripts/verbosity.mjs (JSX text and string literals of 8+ words, InfoTip content excluded).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { count } from '../../scripts/verbosity.mjs'
import { BUDGET } from './verbosityBudget.js'
import { isLong, splitLead } from './verbosity.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const src = (f) => readFileSync(join(DASH, f), 'utf8')
const tipText = (s) => [...s.matchAll(/<InfoTip[\s\S]*?<\/InfoTip>/g)].map((m) => m[0]).join('\n')
const outsideTips = (s) => s.replace(/<InfoTip[\s\S]*?<\/InfoTip>/g, ' ')
const flat = (s) => s.replace(/\s+/g, ' ')

test('InfoTip, WhyDo and Section render an accessible tooltip with the text in the DOM', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-verbose-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import InfoTip from ${P('components', 'ds', 'InfoTip.jsx')}
import WhyDo from ${P('components', 'ds', 'WhyDo.jsx')}
import { Section, PageHead } from ${P('components', 'ds', 'Wf.jsx')}
import CreateDialog from ${P('components', 'ds', 'CreateDialog.jsx')}
const at = (el) => renderToString(<MemoryRouter initialEntries={['/connect/sources']}>{el}</MemoryRouter>)
console.log('@@' + JSON.stringify({
  tip: at(<InfoTip label="About Flight recorder">Content is not captured here.</InfoTip>),
  why: at(<WhyDo why="Because the proxy decides what reaches the model." action={{ label: 'Run the check', to: '/connect/sources' }} />),
  longHint: at(<Section title="Spend" hint="Spend per model over the selected window, priced from the provider rate card.">x</Section>),
  shortHint: at(<Section title="Spend" hint="USD, last 24 h">x</Section>),
  head: at(<PageHead title="Debug setup" purpose="What debug mode is, whether it is on, and how to switch it on. Readable by everyone who is signed in." />),
  dialog: at(<CreateDialog title="Add" onSubmit={() => Promise.resolve()} onClose={() => {}} fields={[
    { name: 'url', label: 'URL', help: 'An https URL on a public host. Changing it withdraws the approval.' },
    { name: 'days', label: 'Days', help: 'Whole days.' }]} />),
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
    const btn = h.tip.match(/<button[^>]*>/)[0]
    assert.match(btn, /type="button"/)
    assert.match(btn, /aria-label="About Flight recorder"/)
    assert.match(btn, /aria-describedby="[^"]+"/)
    assert.match(btn, /aria-expanded="false"/)
    const id = btn.match(/aria-describedby="([^"]+)"/)[1]
    assert.ok(h.tip.includes(`id="${id}" role="tooltip"`), 'tooltip is linked by id')
    assert.ok(h.tip.includes('Content is not captured here.'), 'tooltip content is in the DOM')
    assert.ok(h.tip.includes('var(--cc-surface-3)') && h.tip.includes('var(--cc-text-strong)'), 'dark-theme tokens')
    // WhyDo: the why sentence lives in the tooltip; the action stays a visible link
    assert.ok(/role="tooltip"[\s\S]*Because the proxy decides/.test(h.why))
    assert.ok(h.why.includes('aria-label="Why this matters"') && h.why.includes('Run the check'))
    // Section: a long hint is a tooltip by the title, a short one stays visible
    assert.ok(h.longHint.includes('aria-label="About Spend"') && /role="tooltip"[\s\S]*priced from the provider rate card/.test(h.longHint))
    assert.ok(!h.shortHint.includes('role="tooltip"') && h.shortHint.includes('USD, last 24 h'))
    // PageHead: the first sentence stays as the one orientation line, the rest goes in the tooltip by the title
    assert.ok(h.head.includes('What debug mode is, whether it is on, and how to switch it on.'))
    assert.ok(/role="tooltip"[\s\S]*Readable by everyone who is signed in\./.test(h.head) && h.head.includes('aria-label="About Debug setup"'))
    // CreateDialog: long field help is an InfoTip on the label, short help stays a visible line
    assert.ok(/data-testid="help-url"[\s\S]*aria-label="About URL"[\s\S]*role="tooltip"[\s\S]*withdraws the approval/.test(h.dialog))
    assert.ok(/data-testid="help-days"[^>]*>Whole days\.</.test(h.dialog))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('isLong and splitLead keep a short line visible and send the rest to a tooltip', () => {
  assert.equal(isLong('Whole days.'), false)
  assert.equal(isLong('An https URL on a public host, changed later.'), true)
  assert.deepEqual(splitLead('One short line.'), ['One short line.', ''])
  assert.deepEqual(splitLead('First sentence here. ' + 'word '.repeat(20).trim() + '.'), ['First sentence here.', 'word '.repeat(20).trim() + '.'])
  assert.deepEqual(splitLead('word '.repeat(20).trim()), ['', 'word '.repeat(20).trim()])
})

for (const [file, b] of Object.entries(BUDGET)) {
  test(`verbosity budget: ${file}`, () => {
    const s = src(file)
    const { words } = count(s, 8, { rules: true })
    assert.ok(words <= b.max, `${file}: ${words} visible explanatory words > budget ${b.max}`)
    const tips = flat(tipText(s)), outside = flat(outsideTips(s))
    for (const m of b.moved || []) assert.ok(tips.includes(m), `${file}: moved text not inside an InfoTip: ${m}`)
    for (const v of b.visible || []) assert.ok(outside.includes(v), `${file}: must-stay-visible text missing or hidden: ${v}`)
  })
}
