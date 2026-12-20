// Render test of the page-story kit (EntityLink, PageStory, WhyDo, RunPath, FindingsStrip): react-dom/server over an
// esbuild bundle, like hubMount.test.js. Asserts the data-testids the page contract looks for and the honest states.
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
const RUN = '11111111-1111-4111-8111-111111111111'

test('story kit components render their contract marks', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-story-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import EntityLink from ${P('components', 'ds', 'EntityLink.jsx')}
import PageStory from ${P('components', 'ds', 'PageStory.jsx')}
import WhyDo from ${P('components', 'ds', 'WhyDo.jsx')}
import RunPath from ${P('components', 'ds', 'RunPath.jsx')}
import FindingsStrip from ${P('components', 'ds', 'FindingsStrip.jsx')}
const at = (path, el) => renderToString(<MemoryRouter initialEntries={[path]}>{el}</MemoryRouter>)
const hops = [{ kind: 'workspace', id: 'ws1' }, { kind: 'run', id: '${RUN}' }, { kind: 'span', id: 'sp1', label: 'Read' }]
const out = {
  link: at('/runs', <EntityLink kind="run" id="${RUN}" />),
  linkWs: at('/w/ws1/runs', <EntityLink kind="run" id="${RUN}" />),
  linkOther: at('/w/ws1/runs', <EntityLink kind="run" id="${RUN}" ws="ws2" />),
  storyLoading: at('/runs', <PageStory loading />),
  storyNoData: at('/runs', <PageStory data={null} noData="No runs recorded in this workspace in 24 h" />),
  story: at('/runs', <PageStory data={{ n: 4 }} story={(d) => ({ text: d.n + ' runs failed', tone: 'bad', basis: 'measured', vs: 'yesterday' })} />),
  whyDo: at('/connect/sources', <WhyDo action={{ label: 'Run the check', to: '/connect/sources' }} />),
  whyDoDenied: at('/connect/sources', <WhyDo action={{ label: 'Approve' }} allowed={false} perm="approver" />),
  trail: at('/w/ws1/span/sp1', <RunPath hops={hops} />),
  strip: at('/guard', <FindingsStrip domain="security" findings={[{ key: 'security:r:1', severity: 'high', title: 'Rule r fires with no resolutions', evidence: [{ kind: 'rule', id: 'r' }, { kind: 'run', id: '${RUN}' }], action: { label: 'Tune rule', to: '/guard?rule=r' } }]} />),
  stripEmpty: at('/guard', <FindingsStrip domain="security" findings={[]} coverage={{ state: 'insufficient_data', reason: 'under 20 requests' }} />),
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
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.match(h.link, new RegExp(`data-testid="entity-link"[^>]*|href="/runs/${RUN}"`))
    assert.ok(h.link.includes(`href="/runs/${RUN}"`) && h.link.includes('data-kind="run"'))
    assert.ok(h.linkWs.includes(`href="/w/ws1/runs/${RUN}"`))
    assert.ok(!h.linkOther.includes('href=') && h.linkOther.includes('In another workspace') && h.linkOther.includes('data-testid="entity-link"'))
    assert.ok(h.storyLoading.includes('data-testid="page-story"') && h.storyLoading.includes('Loading...'))
    assert.ok(h.storyNoData.includes('No runs recorded in this workspace in 24 h') && h.storyNoData.includes('data-state="nodata"'))
    assert.ok(h.story.includes('4 runs failed') && h.story.includes('measured') && h.story.includes('vs yesterday'))
    assert.ok(h.whyDo.includes('data-testid="why-do"') && h.whyDo.includes('Run the check') && h.whyDo.includes('href="/connect/sources"'))
    assert.ok(h.whyDoDenied.includes('disabled') && h.whyDoDenied.includes('Needs approver privilege'))
    assert.ok(h.trail.includes('data-testid="run-path"') && h.trail.includes(`href="/w/ws1/runs/${RUN}"`) && h.trail.includes('aria-current="page"'))
    assert.ok(h.strip.includes('data-testid="findings-strip"') && h.strip.includes('Rule r fires') && h.strip.includes('href="/guard?rule=r"') && h.strip.includes(`href="/runs/${RUN}"`))
    assert.ok(h.stripEmpty.includes('Not enough data: under 20 requests'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
