import test from 'node:test'
import assert from 'node:assert/strict'
import {
  kindLabel, pieceLabel, fmtFill, trendPoints, recentRequests, requestOptions, requestNumber, savingsOf, strategyRows,
  shareSegments, fmtRate, fmtApproxUsd, causeRows, advisorRule, fmtAge, kindColor,
} from './contextTab.js'

test('history, tools and MCP are labelled by what they are', () => {
  assert.equal(kindLabel('history'), 'history')
  assert.equal(kindLabel('tool', 'Bash'), 'tool · Bash')
  assert.equal(kindLabel('mcp', 'github'), 'MCP · github')
  assert.equal(kindLabel('response'), 'model reply')
  assert.equal(pieceLabel({ kind: 'history', name: 'user' }), 'history (user)')
  assert.equal(pieceLabel({ kind: 'system', name: 'system' }), 'system')
  assert.equal(pieceLabel({ kind: 'tool', name: 'Read' }), 'tool · Read')
  assert.notEqual(kindColor('history'), kindColor('tool'))
})

test('fill reads the real window, and says so when it is unknown', () => {
  assert.equal(fmtFill({ tokens: 967947, window: 1000000, pct: 96.8 }), '96.8% · 967.9k / 1.00M')
  assert.equal(fmtFill({ tokens: 5000, window: null, pct: null }), '5.0k (window unknown)')
  assert.equal(fmtFill(null), '—')
})

test('the trend keeps the peak and compactions when it is thinned', () => {
  const series = Array.from({ length: 1000 }, (_, i) => ({ total_input: i < 640 ? 1000 + i : 100, pct: 1, compaction: i === 640 }))
  series[638].total_input = 967947
  const pts = trendPoints(series, 100, 638)
  assert.ok(pts.length <= 100)
  assert.ok(pts.some((p) => p.peak && p.n === 639 && p.total === 967947))
  assert.ok(pts.some((p) => p.compaction && p.n === 641))
  assert.equal(trendPoints(series.slice(0, 3), 100).length, 3)
  assert.deepEqual(trendPoints([], 10), [])
})

test('recent requests are newest first and numbered from the start', () => {
  const s = [{ request_id: 'a', total_input: 1 }, { request_id: null, total_input: 2 }, { request_id: 'c', total_input: 3, pct: 60.9 }]
  assert.deepEqual(recentRequests(s, 2).map((r) => r.n), [3, 2])
  assert.deepEqual(requestOptions(s).map((o) => o.value), ['c', 'a'])
  assert.equal(requestOptions(s)[0].label, '#3 · 60.9%')
  assert.equal(requestNumber(s, 'c'), 3)
  assert.equal(requestNumber(s, 'zz'), null)
})

test('savings are the Overview figures (run family), with the $ estimate', () => {
  const s = savingsOf({ total_compression_tokens_saved: 1083410, total_compression_usd_saved: 0.341439, total_compression_tokens_added: 0 })
  assert.deepEqual(s, { tokens: 1083410, added: 0, usd: 0.341439, approx: 0 })
  assert.equal(savingsOf(null).usd, null)
  assert.equal(fmtApproxUsd(0.341439), '≈ $0.34')
  assert.equal(fmtApproxUsd(null), '—')
})

test('strategies get their pipeline labels; shares drop empty sources', () => {
  assert.deepEqual(strategyRows([{ component: 'dedup', saved: 1 }, { component: 'x' }], { dedup: 'Dedup' }).map((r) => r.label), ['Dedup', 'x'])
  const seg = shareSegments([{ kind: 'history', name: '', content: 90, pct: 90, pieces: 3 }, { kind: 'tool', name: 'Bash', content: 10, pct: 10, pieces: 1 }, { kind: 'system', name: '', content: 0, pct: 0 }])
  assert.deepEqual(seg.map((s) => s.label), ['history', 'tool · Bash'])
})

test('cache and advisor helpers', () => {
  assert.equal(fmtRate(0.9593), '95.9%')
  assert.equal(fmtRate(null), '—')
  assert.deepEqual(causeRows({ 'cache expired': 2, 'proxy restarted': 5 }).map((c) => c.cause), ['proxy restarted', 'cache expired'])
  const adv = { findings: [{ rule: 'repeated_reads', key: 'k' }, { rule: 'cache_loss' }], gaps: [{ rule: 'repeated_reads', reason: 'no transcript' }] }
  assert.equal(advisorRule(adv, 'repeated_reads').findings.length, 1)
  assert.equal(advisorRule(adv, 'repeated_reads').gap, 'no transcript')
  assert.equal(advisorRule(null, 'x').findings.length, 0)
  assert.equal(fmtAge({ age_requests: 1 }), 'first sent 1 request ago')
  assert.equal(fmtAge({ age_requests: null }), '')
})
