import test from 'node:test'
import assert from 'node:assert/strict'
import { incidentsHeadline, debugHeadline, QUALITY_HEADLINE, REFUSED, runsHeadline, costHeadline } from './hubHeadlines.js'

test('incidents headline: says why the list is empty, never "all fine" while the detector is off', () => {
  assert.match(incidentsHeadline({ status: { core: 'available', on: false }, incidents: [] }).text, /detector is off/)
  assert.equal(incidentsHeadline({ status: { core: 'available', on: false }, incidents: [] }).tone, 'warn')
  assert.match(incidentsHeadline({ loading: true }).text, /Checking/)
  assert.match(incidentsHeadline({ status: null, incidents: null }).text, /detector is off/)
})

test('incidents headline: counts by status when there are incidents', () => {
  const status = { core: 'available', on: true, has_history: true, watching: new Array(8).fill('x'), tick: {} }
  const h = incidentsHeadline({ status, incidents: [{ status: 'open' }, { status: 'open' }, { status: 'resolved' }, { status: 'acknowledged' }] })
  assert.match(h.text, /3 open|On, watching 8 series, 3 open/)
  assert.match(h.text, /2 open, 1 acknowledged, 1 resolved/)
  assert.equal(h.tone, 'warn')
})

test('debug headline: off says live requests are not held, on says they are, loading and unknown say so', () => {
  assert.equal(debugHeadline({ reachable: true, debug: { enabled: false, available: true } }).text, 'Debug mode is off: live requests are not held.')
  const on = debugHeadline({ reachable: true, debug: { enabled: true } })
  assert.match(on.text, /is on: matching live requests are held/); assert.equal(on.on, true)
  assert.match(debugHeadline(null, true).text, /Checking/)
  assert.match(debugHeadline({ reachable: false }).text, /unknown/)
  assert.match(debugHeadline({ reachable: true, debug: { enabled: false, available: false } }).text, /not available in this build/)
})

test('quality headline states no figure', () => {
  assert.ok(!/\d/.test(QUALITY_HEADLINE.text))
})

test('incidents headline: a refused status read or an excluded detector says so, never "the detector is off"', () => {
  const refused = incidentsHeadline({ status: REFUSED, incidents: null })
  assert.match(refused.text, /could not be read/); assert.ok(!/detector is off/.test(refused.text))
  const ex = incidentsHeadline({ status: null, incidents: null, excluded: true })
  assert.match(ex.text, /excluded by policy/); assert.ok(!/detector is off/.test(ex.text))
})

test('runs headline: counts runs with a warning or a guard stop and names the worst; unreadable says so', () => {
  const runs = [{ run_id: 'a', total_warnings: 2 }, { run_id: 'b', guard_blocks: 1 }, { run_id: 'c' }]
  const h = runsHeadline({ runs })
  assert.match(h.text, /^2 of 3 runs in the last 24 hours had a warning or a guard stop/); assert.equal(h.worst, 'b')
  assert.match(runsHeadline({ runs: [{ run_id: 'c' }] }).text, /none with a warning/)
  assert.match(runsHeadline({ runs: [] }).text, /No run started/)
  assert.match(runsHeadline(REFUSED).text, /could not be read/)
  assert.match(runsHeadline({ runs: Array.from({ length: 500 }, (_, i) => ({ run_id: 'r' + i })) }).text, /newest 500/)
})

test('cost headline: only what was read, dollars marked as an estimate', () => {
  assert.match(costHeadline({ compression: { tokens_saved: 12345, usd_saved: 1.5 } }).text, /12,345 tokens out in the last 30 days, about \$1\.50 \(estimate\)/)
  assert.match(costHeadline({ compression: { tokens_saved: 0 } }).text, /no tokens/)
  assert.match(costHeadline(REFUSED).text, /could not be read/)
  assert.match(costHeadline(null, true).text, /Reading/)
})

test('cost headline: "about" and a scope note when some requests are estimated from older traces', () => {
  const t = costHeadline({ compression: { tokens_saved: 1000, usd_saved: 2, approx_requests: 3 } }).text
  assert.match(t, /took about 1,000 tokens/); assert.match(t, /estimated from older traces/)
  assert.ok(!/about 1,000/.test(costHeadline({ compression: { tokens_saved: 1000, approx_requests: 0 } }).text))
})
