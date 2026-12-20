import test from 'node:test'
import assert from 'node:assert/strict'
import { runningUrl, agoFrom, costText, callsText, rowModel, rows, badgeText, countText, failedText, readFold, writeFold, resolveOpen, FOLD_KEY, SUBTITLE, EMPTY_TEXT, DASH } from './runningNow.js'
import { trendReading, trendArrow } from './trend.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const iso = s => new Date(NOW - s * 1000).toISOString()

test('the read carries only the client filter (the 2 minute window is the server\'s)', () => {
  assert.equal(runningUrl(), '/api/runs/running')
  assert.equal(runningUrl(''), '/api/runs/running')
  assert.equal(runningUrl('codex,claude-code'), '/api/runs/running?clients=codex%2Cclaude-code')
})

test('the subtitle says what running means and that the proxy cannot see the true state', () => {
  assert.match(SUBTITLE, /activity in the last 2 min/)
  assert.match(SUBTITLE, /cannot see a run's true state/)
})

test('time, cost and call formatting; unknown is the dash, never a number', () => {
  assert.equal(agoFrom(iso(3), NOW), 'just now')
  assert.equal(agoFrom(iso(42), NOW), '42 s ago')
  assert.equal(agoFrom(iso(180), NOW), '3 min ago')
  assert.equal(agoFrom(iso(3900), NOW), '1 h 5 min ago')
  assert.equal(agoFrom(null, NOW), DASH)
  assert.equal(agoFrom('not a date', NOW), DASH)
  assert.equal(costText(0.4213), '$0.42 est.')
  assert.equal(costText(0.0031), '$0.0031 est.')
  assert.equal(costText(null), DASH)
  assert.equal(costText(undefined), DASH)
  assert.equal(callsText(1), '1 call')
  assert.equal(callsText(1234), '1,234 calls')
  assert.equal(callsText(null), DASH)
})

test('a row: client label, model, started and last activity, tool in flight, calls and the estimated cost; the link is workspace-prefixed when asked', () => {
  const r = { run_id: 'abc-1', client: 'claude-code', client_label: 'Claude Code', model: 'claude-opus-5-5', started_at: iso(300), last_activity_at: iso(20), tool_in_flight: 'Bash', calls: 12, cost_usd: 1.5 }
  const m = rowModel(r, NOW, p => `/w/ws1${p}`)
  assert.equal(m.href, '/w/ws1/runs/abc-1')
  assert.deepEqual([m.client, m.model, m.started, m.last, m.tool, m.calls, m.cost], ['Claude Code', 'claude-opus-5-5', '5 min ago', '20 s ago', 'Bash', '12 calls', '$1.50 est.'])
  assert.match(m.text, /Claude Code · claude-opus-5-5 · started 5 min ago · last activity 20 s ago · Bash in flight · 12 calls · \$1\.50 est\./)
})

test('unknown fields show the dash and no tool is said to be absent as a fact', () => {
  const m = rowModel({ run_id: 'u1', client: '', model: null, started_at: null, last_activity_at: iso(5), tool_in_flight: null, calls: 0, cost_usd: null }, NOW)
  assert.deepEqual([m.model, m.started, m.cost, m.tool], [DASH, DASH, DASH, null])
  assert.match(m.text, /no tool in flight/)
  assert.doesNotMatch(m.text, /undefined|NaN|null/)
  assert.equal(rows(null, NOW).length, 0)
  assert.equal(rows({ runs: 'x' }, NOW).length, 0)
})

test('count and cap text, the badge, the empty state and a read that could not run', () => {
  assert.equal(countText({ count: 0, runs: [] }), EMPTY_TEXT)
  assert.equal(countText({ count: 3, runs: [1, 2, 3] }), '3 running')
  assert.equal(countText({ count: 34, runs: new Array(20).fill({}), truncated: true }), '34 running, newest 20 shown')
  assert.equal(badgeText({ count: 34, runs: new Array(20).fill({}) }), '34')   // the true count, not the cap
  assert.equal(badgeText({ count: 0, runs: [] }), '0')
  assert.equal(badgeText(null), DASH)
  assert.equal(countText({ available: false, reason: 'this read took longer than the dashboard allows' }), 'not available (this read took longer than the dashboard allows)')
  assert.equal(badgeText({ available: false, reason: 'x' }), DASH)
  assert.equal(countText(null), DASH)
  assert.equal(failedText('HTTP 503'), 'not available (HTTP 503)')
  assert.match(failedText(''), /^not available \(/)
})

const memory = (init = {}) => { const m = { ...init }; return { getItem: k => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = String(v) }, m } }

test('fold persistence: remembered per viewer, default by count, safe without storage', () => {
  assert.equal(resolveOpen(null, 3), true)      // nothing saved, something running: open
  assert.equal(resolveOpen(null, 0), false)     // nothing saved, nothing running: collapsed
  assert.equal(resolveOpen(null, undefined), false)
  assert.equal(resolveOpen(false, 5), false)    // the viewer's choice wins
  assert.equal(resolveOpen(true, 0), true)
  const s = memory()
  assert.equal(readFold(s), null)
  assert.equal(writeFold(s, false), true)
  assert.equal(s.m[FOLD_KEY], '0')
  assert.equal(readFold(s), false)
  writeFold(s, true)
  assert.equal(readFold(s), true)
  assert.equal(readFold(memory({ [FOLD_KEY]: 'garbage' })), null)
  // storage that throws, or none at all: the section still works
  const bad = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
  assert.equal(readFold(bad), null)
  assert.equal(writeFold(bad, true), false)
  assert.equal(readFold(null), null)
  assert.equal(writeFold(undefined, true), false)
})

test('trend reading: the arrow is the direction of the numbers, the colour the sentiment (spend up is a warning, not a down arrow)', () => {
  const up = trendReading([1, 1, 2, 2], { higherIsBetter: false })          // spend rising
  assert.deepEqual([up.arrow, up.moved, up.tone, up.verdict, up.dir], ['▲', 'up', 'warn', 'worse', 'worsening'])
  assert.match(up.text, /^Rising · up 100% vs first half$/)
  assert.match(up.sr, /rising, up 100 percent compared with the first half of the window, which is worse/)
  const down = trendReading([2, 2, 1, 1], { higherIsBetter: false })        // spend falling
  assert.deepEqual([down.arrow, down.tone, down.verdict, down.dir], ['▼', 'good', 'better', 'improving'])
  assert.match(down.text, /^Falling · down 50% vs first half$/)
  const hit = trendReading([0.5, 0.5, 0.9, 0.9], { higherIsBetter: true })  // cache hit rate rising is good
  assert.deepEqual([hit.arrow, hit.tone, hit.verdict], ['▲', 'good', 'better'])
  const flat = trendReading([1, 1, 1.01, 1], { higherIsBetter: false })
  assert.deepEqual([flat.arrow, flat.tone, flat.moved], ['▬', 'flat', 'flat'])
  const few = trendReading([1, 2], { higherIsBetter: false })
  assert.deepEqual([few.dir, few.arrow, few.text], ['needs data', '·', 'Trend: needs data'])
  assert.equal(trendReading([0, 0, 5, 5]).text.includes('>999%'), true)
  assert.equal(trendArrow([1, 1, 2, 2]), '▲')
  assert.equal(trendArrow([2, 2, 1, 1]), '▼')
})
