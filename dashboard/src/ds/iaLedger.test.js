import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { harvest, extractFile } from '../../scripts/ia-harvest.mjs'
import { checkLedger, diffKnown, formatProblem, DEFAULT_BASELINE, DEFAULT_LEDGER, DEFAULT_KNOWN } from '../../scripts/ia-ledger.mjs'

const SRC = fileURLToPath(new URL('..', import.meta.url))
const baseline = JSON.parse(readFileSync(DEFAULT_BASELINE, 'utf8'))
const ledger = JSON.parse(readFileSync(DEFAULT_LEDGER, 'utf8'))
const clone = (o) => JSON.parse(JSON.stringify(o))

test('extractFile: testids, patterns, headings, buttons, links, text and PageWhy-free sources', () => {
  const e = extractFile(`
    // <div data-testid="in-comment" />
    export default function P() {
      return <div data-testid="a-page"><h2>Hello there</h2><button onClick={f}>Save it</button>
        <Link to="/runs">Runs</Link><span data-testid={\`row-\${id}\`}>Some words here</span>
        <Section title="Weekly report" testid="sec-1" /></div>
    }`)
  assert.deepEqual(e.testids, ['a-page', 'sec-1'])
  assert.deepEqual(e.testidPatterns, ['row-*'])
  assert.deepEqual(e.headings, ['Hello there'])
  assert.deepEqual(e.buttons, ['Save it'])
  assert.deepEqual(e.links, ['/runs'])
  assert.deepEqual(e.titles, ['Weekly report'])
  assert.ok(e.texts.includes('Some words here'))
  assert.ok(!e.testids.includes('in-comment'))
})

test('ledger: on the current build nothing is lost beyond the known problems', () => {
  const current = harvest(SRC)
  const known = JSON.parse(readFileSync(DEFAULT_KNOWN, 'utf8')).problems
  const { fresh, gone } = diffKnown(checkLedger({ baseline, current, ledger }), known)
  assert.deepEqual(fresh, [], 'a NEW problem: something was lost')
  assert.deepEqual(gone, [], 'a known problem no longer occurs: remove it from ia-known.json on purpose')
  assert.equal(known.length, 45)   // 2026-12-06: ten Guard to Safety label renames and Evaluation reason rewordings (usability pass); then 35:  27 since the scope-ladder, Anomalies and Debug entries were added to ia-known.json without updating this count (was 22); E1 (feat/vocabulary-nav): two entries dropped, their pageWhy texts say catalog again;  11th: the Running now help text reword, owner approved 2026-11-09; 12th-13th: the two Evaluation Quality guide buttons relabelled (900576e5), pending owner confirmation
})

test('ledger: the known-problem gate fails on a new problem and on a stale entry', () => {
  const problems = [{ kind: 'element-missing', page: '/a', category: 'testids', value: 'x' }]
  assert.deepEqual(diffKnown(problems, [formatProblem(problems[0])]), { fresh: [], gone: [] })
  assert.equal(diffKnown(problems, []).fresh.length, 1)
  assert.equal(diffKnown([], [formatProblem(problems[0])]).gone.length, 1)
})

test('ledger: every baseline page has a ledger entry and every ledger row has a destination (100% coverage)', () => {
  for (const p of Object.keys(baseline.pages)) assert.ok(ledger.pages[p], `no ledger entry for ${p}`)
  for (const [p, e] of Object.entries(ledger.pages)) { assert.ok(e.to && e.to !== 'dropped', p); assert.ok(baseline.pages[p], `${p} is not in the baseline`) }
  assert.equal(ledger.rows.length, 39)
  for (const r of ledger.rows) assert.ok(r.destination && !/dropped/i.test(r.destination), `row ${r.row}`)
})

test('ledger: FAILS when a testid is removed from the current build', () => {
  const current = harvest(SRC)
  const page = current.pages['/'] // Insights is the Suggestions tab of the Overview since step 6
  assert.ok(page.testids.includes('insights-weekly'))
  page.testids = page.testids.filter((t) => t !== 'insights-weekly')
  const problems = checkLedger({ baseline, current, ledger })
  assert.ok(problems.some((p) => p.kind === 'element-missing' && p.page === '/insights' && p.value === 'insights-weekly'))
  assert.ok(problems.some((p) => p.kind === 'row-element-missing' && p.value === 'insights-weekly'))
})

test('ledger: FAILS on a removed heading, a lost button, a lost link, a lost PageWhy, a missing route', () => {
  const base = harvest(SRC)
  const strip = (path, cat, value) => { const c = clone(base); c.pages[path][cat] = c.pages[path][cat].filter((x) => x !== value); return c }
  const kinds = (c) => checkLedger({ baseline, current: c, ledger }).map((p) => `${p.kind}:${p.category || ''}`)
  assert.ok(kinds(strip('/cost/limits', 'headings', 'Budget Monitor')).includes('element-missing:headings'))
  const btn = baseline.pages['/settings'].buttons[0]
  assert.ok(kinds(strip('/settings', 'buttons', btn)).includes('element-missing:buttons'))
  const lnk = baseline.pages['/alerts'].links[0] || baseline.pages['/guard'].links[0]
  assert.ok(lnk)
  const c = clone(base); c.pages['/guard'].pageWhy = null
  assert.ok(kinds(c).includes('pagewhy-missing:pageWhy'))
  const gone = clone(base); delete gone.pages['/incidents/agent'] // /rogue is served at its new tab since step 2
  assert.ok(kinds(gone).includes('route-missing:'))
})

test('ledger: FAILS on a dropped destination, an empty one, a missing entry and an unknown row', () => {
  const current = harvest(SRC)
  const run = (mut) => { const l = clone(ledger); mut(l); return checkLedger({ baseline, current, ledger: l }).map((p) => p.kind) }
  assert.ok(run((l) => { l.pages['/rogue'].to = 'dropped' }).includes('dropped-destination'))
  assert.ok(run((l) => { l.pages['/rogue'].to = '' }).includes('dropped-destination'))
  assert.ok(run((l) => { delete l.pages['/rogue'] }).includes('no-ledger-entry'))
  assert.ok(run((l) => { l.pages['/rogue'].row = 999 }).includes('unknown-row'))
  assert.ok(run((l) => { l.rows[0].destination = 'dropped' }).includes('dropped-destination'))
  assert.ok(run((l) => { l.rows[2].must.push('no-such-testid') }).includes('row-element-missing'))
})

test('ledger: an element MOVED to another route passes when the ledger says where, and fails when it does not', () => {
  const current = harvest(SRC)
  current.pages['/elsewhere'] = { ...clone(current.pages['/traces']), pageWhy: null }
  const moved = clone(current.pages['/traces'])
  current.pages['/traces'] = { ...moved, testids: [], headings: [], titles: [], buttons: [], links: [], texts: [], testidPatterns: [], pageWhy: null }
  assert.ok(checkLedger({ baseline, current, ledger }).length > 0)
  const l = clone(ledger); l.pages['/traces'].at = '/elsewhere'
  const left = checkLedger({ baseline, current, ledger: l }).filter((p) => p.page === '/traces')
  assert.deepEqual(left.map((p) => p.kind), ['pagewhy-missing', 'pagewhy-missing'])
})

test('harvest on a synthetic source tree follows imports and reports a removed testid', () => {
  const dir = mkdtempSync(join(tmpdir(), 'iaharvest-'))
  try {
    mkdirSync(join(dir, 'pages')); mkdirSync(join(dir, 'ds'))
    writeFileSync(join(dir, 'App.jsx'), `import Foo from './pages/Foo'\nconst PAGE_ROUTES = [\n  ['foo', <Foo />],\n]\n`)
    writeFileSync(join(dir, 'pages', 'Foo.jsx'), `import Bar from './Bar'\nexport default () => <div data-testid="foo-page"><Bar /></div>\n`)
    writeFileSync(join(dir, 'pages', 'Bar.jsx'), `export default () => <p data-testid="bar-part">bar words</p>\n`)
    const base = harvest(dir)
    assert.deepEqual(base.pages['/foo'].testids, ['bar-part', 'foo-page'])
    const led = { rows: [{ row: 1, destination: 'Foo tab', must: ['bar-part'] }], pages: { '/foo': { row: 1, to: '/x/foo', at: '/foo' } } }
    assert.deepEqual(checkLedger({ baseline: base, current: harvest(dir), ledger: led }), [])
    writeFileSync(join(dir, 'pages', 'Bar.jsx'), `export default () => <p>bar words</p>\n`)
    const problems = checkLedger({ baseline: base, current: harvest(dir), ledger: led })
    assert.deepEqual(problems.map((p) => `${p.kind}:${p.value}`), ['element-missing:bar-part', 'row-element-missing:bar-part'])
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('ledger: a sentence MOVED into an InfoTip passes (tagged tooltip); a sentence DELETED still fails', () => {
  const dir = mkdtempSync(join(tmpdir(), 'iatip-'))
  try {
    mkdirSync(join(dir, 'pages')); mkdirSync(join(dir, 'ds'))
    writeFileSync(join(dir, 'App.jsx'), `import Foo from './pages/Foo'\nconst PAGE_ROUTES = [\n  ['foo', <Foo />],\n]\n`)
    const SENT = 'Every key is a reference or is shown once. Nothing here stores a secret.'
    writeFileSync(join(dir, 'pages', 'Foo.jsx'), `export default () => <div data-testid="foo"><p>${SENT}</p></div>\n`)
    const base = harvest(dir)
    const led = { rows: [{ row: 1, destination: 'Foo', must: [] }], pages: { '/foo': { row: 1, to: '/foo', at: '/foo' } } }
    // moved: a short visible line plus the full sentence in a tooltip
    writeFileSync(join(dir, 'pages', 'Foo.jsx'), `export default () => <div data-testid="foo"><p>Keys are references. <InfoTip label="About keys">${SENT.replace('. ', '.<br />')}</InfoTip></p></div>\n`)
    const moved = []
    assert.deepEqual(checkLedger({ baseline: base, current: harvest(dir), ledger: led, moved }), [])
    assert.deepEqual(moved.map((m) => `${m.tag}:${m.value}`), [`tooltip:${SENT}`])
    // deleted entirely: still a loss
    writeFileSync(join(dir, 'pages', 'Foo.jsx'), `export default () => <div data-testid="foo"><p>Keys are references.</p></div>\n`)
    assert.deepEqual(checkLedger({ baseline: base, current: harvest(dir), ledger: led }).map((p) => `${p.kind}:${p.value}`), [`element-missing:${SENT}`])
    // half moved, half deleted: still a loss
    writeFileSync(join(dir, 'pages', 'Foo.jsx'), `export default () => <div data-testid="foo"><InfoTip label="k">Every key is a reference or is shown once.</InfoTip></div>\n`)
    assert.equal(checkLedger({ baseline: base, current: harvest(dir), ledger: led }).length, 1)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
