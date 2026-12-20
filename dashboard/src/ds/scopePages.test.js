import test from 'node:test'
import assert from 'node:assert/strict'
import { summaryView, budgetView, complianceView, runsNote, missText, isCounted, OVERALL_PARTS, PAGE_SCOPE_VIEW, RUNS_LISTED } from './scopePages.js'
import { supports, parseScope, scopeParams } from './scope.js'

const RUN = '00000000-0000-4000-8000-000000000001'

test('the page scope offers run, runs, session and overall, as the Compression view does', () => {
  for (const k of ['run', 'runs', 'session', 'overall']) assert.equal(supports(PAGE_SCOPE_VIEW, k), true)
  assert.equal(isCounted(parseScope(new URLSearchParams(`run=${RUN}`))), true)
  assert.equal(isCounted(parseScope(new URLSearchParams('session=s1'))), true)
  assert.equal(isCounted(parseScope(new URLSearchParams('range=7d'))), false, 'overall reads stay as they were')
  assert.equal(scopeParams(parseScope(new URLSearchParams('session=s1'))).toString(), 'session=s1')
})

test('summaryView passes the server figures through and lists the runs in the order sent', () => {
  const v = summaryView({
    spend: { cost: 1.5, approximate: true, requests: 7, cache_savings: 0.4, unpriced_requests: 1 }, cache: { hit_rate: 0.25, misses: 2, miss_cost_usd: 0.1 },
    compression: { tokens_saved: 450, tokens_added: 2, usd_saved: 0.45, pct_of_input: 18.4, approx_requests: 1 }, safety: { warned: 3, blocked: 1, errors: 0 },
    guard: { total: 3, by_kind: [{ kind: 'loop', action: 'warn', events: 2, usd: 1 }] }, decisions: { total: 4, by_outcome: [{ outcome: 'ok', decisions: 4 }] },
    telemetry: { packets: 5, pii_detections: 2, secret_detections: 0, blocked_packets: 1, avg_quality: 0.9 },
    runs: [{ run_id: 'r1', title: 't', cost_usd: 1, requests: 3, tokens_saved: 10 }, { run_id: 'r2', cost_usd: 0.5 }], runs_total: 9, run_count: 9, family_count: 12,
  })
  assert.equal(v.spend.cost, 1.5); assert.equal(v.spend.approx, true); assert.equal(v.cache.rate, 0.25); assert.equal(v.compression.pct, 18.4)
  assert.deepEqual(v.guard.kinds, [{ label: 'loop warn', events: 2, usd: 1, usdLabel: 'predicted loss or threshold' }]); assert.equal(v.findings.quality, 0.9)
  assert.deepEqual(v.runs.map((r) => [r.id, r.to, r.cost]), [['r1', '/runs/r1', 1], ['r2', '/runs/r2', 0.5]])
  assert.equal(v.total, 9); assert.equal(v.family, 12)
})
test('summaryView of nothing is zeros and no quality, never invented', () => {
  const v = summaryView(null)
  assert.equal(v.spend.cost, 0); assert.equal(v.findings.quality, null); assert.deepEqual(v.runs, []); assert.equal(v.total, 0)
})
test('the runs note states the cap of 50 and the total', () => {
  assert.equal(RUNS_LISTED, 50)
  assert.match(runsNote(50, 80), /Showing the 50 runs \(the costliest first\) of 80; the figures above include all 80/)
  assert.match(runsNote(3, 3), /All 3 runs behind/); assert.match(runsNote(1, 1), /All 1 run behind/); assert.equal(runsNote(0, 0), '')
})
test('missText separates not found from a failure', () => {
  assert.match(missText('session', 'run or session not found', 'the overview'), /No Session ID with this id was found/)
  assert.match(missText('run', 'HTTP 500', 'the budget'), /Could not load the budget for this run: HTTP 500/)
})
test('budgetView orders slots by compressed tokens and keeps the spans', () => {
  const v = budgetView({ total_raw: 100, total_compressed: 60, total_savings: 40, slots: { 'a/tool': { agent_id: 'a', source_type: 'tool', raw_tokens: 10, compressed_tokens: 5, savings: 5, count: 1 }, 'a/user': { agent_id: 'a', source_type: 'user', raw_tokens: 90, compressed_tokens: 55, savings: 35, count: 2 } },
    by_source: [{ source_type: 'user', tokens: 55, pct: 91.7 }], spans: [{ span_id: 's1' }], runs: [{ run_id: 'r1', packets: 3, raw: 100, compressed: 60 }], runs_total: 1 })
  assert.deepEqual(v.slots.map((s) => s.key), ['a/user', 'a/tool']); assert.equal(v.totals.saved, 40); assert.equal(v.spans.length, 1); assert.equal(v.runs[0].to, '/runs/r1')
})
test('complianceView counts protection, restores and refusals and treats a missing key flag as present', () => {
  const v = complianceView({ stored: 3, by_protection: { redacted: 1, tokenized: 2 }, restorable: 2, restores: 4, restores_refused: 1, vault_key: false,
    pii_detections: 2, packets_with_run: 5, runs: [{ run_id: 'r1', stored: 3, restores: 4, refused: 1 }], runs_total: 1, proofs: [{ packet_id: 'p' }] })
  assert.deepEqual(v.protection, { redacted: 1, tokenized: 2, legacy: 0 }); assert.equal(v.restores, 4); assert.equal(v.refused, 1); assert.equal(v.vaultKey, false)
  assert.equal(complianceView({}).vaultKey, true); assert.equal(v.proofs.length, 1)
})
test('every overall part of every page names a reason', () => {
  for (const [page, parts] of Object.entries(OVERALL_PARTS)) {
    assert.ok(parts.length, page)
    for (const p of parts) { assert.ok(p.label && p.reason.length > 20, `${page}/${p.id}`) }
  }
})
