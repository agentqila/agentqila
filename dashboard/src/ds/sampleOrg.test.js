// The sample organization card and banner: pure helpers, then the server-rendered states (same esbuild render as onboarding.test.js).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { createsList, cardState, failureWords, forceable, sampleIds, offerSample, BANNER_TEXT } from './sampleOrg.js'

test('what it creates is listed in words from the server counts', () => {
  const l = createsList({ departments: 3, workspaces: 4, people: 6, runs: 20 })
  assert.equal(l.length, 4)
  assert.match(l[0], /Acme Corp \(sample\), with 3 departments/); assert.match(l[1], /4 workspaces/); assert.match(l[2], /6 people who cannot sign in/); assert.match(l[3], /20 runs/)
  assert.match(createsList(null)[1], /4 workspaces/, 'no answer yet: the defaults')
})

test('card state: loading, error, present, blocked with force, absent with a blend note', () => {
  assert.equal(cardState(null).kind, 'loading'); assert.equal(cardState({ loading: true }).kind, 'loading')
  assert.deepEqual(cardState({ error: 'HTTP 500' }), { kind: 'error', words: 'HTTP 500' })
  assert.equal(cardState({ data: { present: true } }).kind, 'present')
  const b = cardState({ data: { present: false, plan: { action: 'refuse', code: 'looks_real', reason: 'It looks real.', forceable: true } } })
  assert.deepEqual([b.kind, b.words, b.forceable], ['blocked', 'It looks real.', true])
  assert.equal(cardState({ data: { plan: { action: 'refuse', code: 'name_taken', forceable: false } } }).forceable, false)
  const a = cardState({ data: { present: false, plan: { action: 'create', blend: true, note: 'Your own runs stay.' } } })
  assert.deepEqual([a.kind, a.blend, a.note], ['absent', true, 'Your own runs stay.'])
})

test('failure words prefer the server reason; force only when the server allows it', () => {
  assert.equal(failureWords({ body: { reason: 'Names clash.' }, message: 'x' }), 'Names clash.')
  assert.equal(failureWords({ message: 'boom' }), 'boom'); assert.match(failureWords(null), /Nothing was changed/)
  assert.equal(forceable({ body: { forceable: true } }), true); assert.equal(forceable({ body: { forceable: false } }), false); assert.equal(forceable(null), false)
})

test('ids, the placeholder-only offer and the banner words', () => {
  const ids = sampleIds({ ids: { departments: ['d1'], workspaces: ['w1', 'w2'] } })
  assert.ok(ids.departments.has('d1') && ids.workspaces.has('w2') && ids.principals.size === 0)
  assert.equal(offerSample({ data: { present: false } }, true), true)
  assert.equal(offerSample({ data: { present: true } }, true), false, 'already loaded')
  assert.equal(offerSample({ data: { present: false } }, false), false, 'real departments exist')
  assert.equal(offerSample({ loading: true }, true), false); assert.equal(offerSample({ error: 'x' }, true), false)
  assert.match(BANNER_TEXT, /sample data/)
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('render: the card states and the banner', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-sample-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { SampleOrgCardView, SampleBannerView } from ${P('components', 'ds', 'SampleOrg.jsx')}
const noop = () => {}
const CREATES = { departments: 3, workspaces: 4, people: 6, runs: 20 }
const R = (el) => renderToString(el)
const out = {
  absent: R(<SampleOrgCardView status={{ data: { present: false, creates: CREATES, plan: { action: 'create' } } }} onLoad={noop} onRemove={noop} optional />),
  blend: R(<SampleOrgCardView status={{ data: { present: false, creates: CREATES, plan: { action: 'create', blend: true, note: 'Your own runs stay as they are.' } } }} onLoad={noop} onRemove={noop} />),
  blocked: R(<SampleOrgCardView status={{ data: { present: false, creates: CREATES, plan: { action: 'refuse', reason: 'It looks real.', forceable: true } } }} onLoad={noop} onRemove={noop} />),
  hard: R(<SampleOrgCardView status={{ data: { present: false, creates: CREATES, plan: { action: 'refuse', reason: 'Names clash.', forceable: false } } }} onLoad={noop} onRemove={noop} />),
  present: R(<SampleOrgCardView status={{ data: { present: true, creates: CREATES } }} onLoad={noop} onRemove={noop} />),
  loading: R(<SampleOrgCardView status={{ loading: true }} onLoad={noop} onRemove={noop} />),
  error: R(<SampleOrgCardView status={{ loading: false, error: 'HTTP 500' }} onLoad={noop} onRemove={noop} />),
  compact: R(<SampleOrgCardView status={{ data: { present: false, creates: CREATES, plan: { action: 'create' } } }} onLoad={noop} onRemove={noop} compact />),
  banner: R(<SampleBannerView present onRemove={noop} />),
  noBanner: R(<SampleBannerView present={false} onRemove={noop} />),
}
console.log('@@' + JSON.stringify(out))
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
    const h = JSON.parse(raw.split(String.fromCharCode(10)).find(l => l.startsWith('@@')).slice(2))
    assert.match(h.absent, /Load a sample organization/); assert.match(h.absent, /Optional/); assert.match(h.absent, /data-testid="sample-creates"/)
    assert.match(h.absent, /data-testid="sample-load"/); assert.doesNotMatch(h.absent, /sample-remove/); assert.match(h.absent, /remove it any time/i)
    assert.match(h.blend, /data-testid="sample-blend"/); assert.match(h.blend, /Your own runs stay as they are/)
    assert.match(h.blocked, /data-testid="sample-blocked"/); assert.match(h.blocked, /It looks real/); assert.doesNotMatch(h.blocked, /disabled=""/, 'force can override: the button works')
    assert.match(h.hard, /Names clash/); assert.match(h.hard, /disabled=""/, 'a name clash cannot be forced: the button is off')
    assert.match(h.present, /Sample organization is loaded/); assert.match(h.present, /data-testid="sample-remove"/); assert.doesNotMatch(h.present, /sample-load/)
    assert.match(h.loading, /role="status"/); assert.match(h.error, /role="alert"/); assert.match(h.error, /HTTP 500/)
    assert.doesNotMatch(h.compact, /data-testid="sample-creates"/)
    assert.match(h.banner, /data-testid="sample-banner"/); assert.match(h.banner, /Showing sample data/); assert.match(h.banner, /role="status"/); assert.match(h.banner, />Remove</)
    assert.equal(h.noBanner, '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
