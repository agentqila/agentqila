import test from 'node:test'
import assert from 'node:assert/strict'
import { chipView, sourceNote, sourceRows, detailLines, viaLine, pathBadge, splitRows, coverageFigure, ago, PATHS, STATE_LABEL } from './sources.js'
import { originBadge, clientLabel, ORIGIN_FILTERS } from '../runsShared.js'
import { runProvenance } from './provenanceView.js'

const NOW = 1_000_000

test('chip: colour, label and a tooltip that says why and since when', () => {
  const v = chipView({ chip: { colour: 'red', label: 'Source down', text: 'The proxy is not answering.', since: NOW - 7200 } }, NOW)
  assert.equal(v.colour, 'red')
  assert.match(v.tip, /The proxy is not answering\./)
  assert.match(v.tip, /Since .*\(2 h ago\)/)
  assert.match(v.dot, /red/)
})

test('chip: nothing read yet is grey and says so, never a guess', () => {
  const v = chipView(null, NOW)
  assert.equal(v.colour, 'grey')
  assert.match(v.tip, /not been read/)
  assert.equal(chipView({ chip: { colour: 'green', label: 'Sources ok', text: 'ok', since: null } }, NOW).tip, 'ok')
})

test('ago: units', () => {
  assert.equal(ago(NOW - 10, NOW), 'just now')
  assert.equal(ago(NOW - 600, NOW), '10 min ago')
  assert.equal(ago(NOW - 7200, NOW), '2 h ago')
  assert.equal(ago(NOW - 3 * 86400, NOW), '3 d ago')
  assert.equal(ago(null, NOW), '')
})

test('a down or silent source explains an empty page; a source never heard from does not', () => {
  const down = { sources: [{ id: 'proxy', state: 'down', text: 'The proxy is not answering.', since: NOW - 3600 }] }
  assert.match(sourceNote(down, NOW), /A data source may be the cause: The proxy is not answering\. \(since 60 min ago\)/)
  const silent = { sources: [{ id: 'proxy', state: 'ok' }, { id: 'embedded', state: 'silent', text: 'No embedded host has uploaded for 2 d.', since: null }] }
  assert.match(sourceNote(silent, NOW), /embedded host/)
  assert.equal(sourceNote({ sources: [{ id: 'embedded', state: 'not_configured', text: 'x' }, { id: 'mcp', state: 'off', text: 'y' }] }, NOW), '')
  assert.equal(sourceNote(null, NOW), '')
})

test('rows carry the state words and the detail lines the server sent', () => {
  const rows = sourceRows({ sources: [
    { id: 'proxy', label: 'Proxy', state: 'ok', text: 'up', since: null, detail: { version: '0.2.0', core_match: true, loader_failures: 2, last_request_at: NOW - 120, requests_per_min: 1.4 } },
    { id: 'embedded', label: 'Embedded SDK', state: 'not_configured', text: 'none', detail: {} },
  ] }, NOW)
  assert.equal(rows[0].stateLabel, 'Reporting')
  assert.equal(rows[1].stateLabel, STATE_LABEL.not_configured)
  assert.deepEqual(rows[0].lines, ['Version 0.2.0, up to date', 'Settings loader failures: 2', 'Last request 2 min ago', '1.4 requests per minute (last 5 min)'])
  assert.deepEqual(rows[1].lines, [])
  assert.deepEqual(detailLines({ id: 'embedded', detail: { placement: 'proxy_only', hosts_24h: 1, hosts_ever: 3, languages: ['python'], sdk_versions: ['1.2.3'], calls_24h: 5 } }, NOW),
    ['Placement: proxy only', '1 host in the last 24 hours (3 ever)', 'Languages: python', 'SDK versions: 1.2.3', '5 embedded calls in the last 24 hours'])
  assert.deepEqual(detailLines({ id: 'mcp', detail: { calls_24h: 1 } }, NOW), ['1 call in the last 24 hours'])
})

test('last seen via', () => {
  assert.equal(viaLine({ last_seen_via: { path: 'embedded', at: NOW - 300 } }, NOW), 'Last seen via embedded SDK, 5 min ago')
  assert.equal(viaLine({ last_seen_via: null }, NOW), '')
})

test('path badge: a run with no path reads not recorded, never a guess', () => {
  assert.equal(pathBadge({ path: 'hybrid' }).label, 'hybrid')
  assert.equal(pathBadge({ path: 'proxy' }).muted, false)
  const none = pathBadge({ path: null })
  assert.equal(none.label, 'not recorded')
  assert.equal(none.id, 'unrecorded')
  assert.equal(none.muted, true)
  assert.equal(pathBadge({}).id, 'unrecorded')
  assert.equal(pathBadge({ path: 'bogus' }).id, 'unrecorded')
  assert.deepEqual(PATHS.map((p) => p.id), ['proxy', 'embedded', 'gateway', 'hybrid', 'unrecorded'])
})

test('split rows: shares of requests, cost and savings', () => {
  const rows = splitRows({ paths: [
    { path: 'proxy', requests: 3, cost_usd: 3, savings_usd: 1 }, { path: 'unrecorded', requests: 1, cost_usd: 1, savings_usd: 0 },
  ], totals: { requests: 4, cost_usd: 4, savings_usd: 1 } })
  assert.deepEqual(rows.map((r) => [r.label, r.requestShare, r.costShare, r.savingsShare]), [['proxy', 75, 75, 100], ['Not recorded', 25, 25, 0]])
  assert.deepEqual(splitRows(null), [])
  assert.equal(splitRows({ paths: [{ path: 'proxy', requests: 0, cost_usd: 0, savings_usd: 0 }], totals: { requests: 0, cost_usd: 0, savings_usd: 0 } })[0].requestShare, 0)
})

test('coverage figure leaves legacy runs out and names them and the reasons', () => {
  const f = coverageFigure({ total: 100, legacy: 90, judged: 10, unknown: 4, unknown_rate: 0.4, unknown_reasons: { hook: 3, not_recorded: 1 } })
  assert.equal(f.value, '60% decided')   // coverage = 100% minus the unknown rate
  assert.match(f.sub, /4 of 10 classifiable runs unknown · 90 recorded before classification, left out/)
  assert.deepEqual(f.reasons, ['3 a hook prompt', '1 reason not recorded (older run)'])
  assert.equal(f.tone, 'text-amber-300')
  const none = coverageFigure({ total: 5, legacy: 5, judged: 0, unknown: 0, unknown_rate: null, unknown_reasons: {} })
  assert.equal(none.value, 'n/a')
  assert.match(none.sub, /no classifiable run in this window · 5 recorded before classification, left out/)
  assert.equal(coverageFigure(null), null)
  assert.equal(coverageFigure(undefined), null)
})

test('legacy origin and client read as recorded before classification, greyed', () => {
  assert.deepEqual(originBadge({ origin: 'legacy' }), { id: 'legacy', label: 'recorded before classification', sender: '', muted: true })
  assert.equal(clientLabel({ client: 'legacy' }), 'recorded before classification')
  assert.equal(clientLabel({ client: '' }), 'unknown client')
  assert.equal(clientLabel({ client: 'claude_code' }), 'claude_code')
  // a new undecided run shows its reason; an old undecided one still shows nothing
  assert.equal(originBadge({ origin: 'unknown', origin_reason: 'continued' }).reason, 'continued')
  assert.equal(originBadge({ origin: 'unknown' }), null)
  assert.deepEqual(ORIGIN_FILTERS.slice(-2).map((o) => o.id), ['unknown', 'legacy'])
})

test('provenance names the legacy origin and client', () => {
  const items = runProvenance({ run: { origin: 'legacy', client: 'legacy' } }, null, null)
  assert.equal(items.find((i) => i.key === 'origin').value, 'Recorded before classification')
  assert.equal(items.find((i) => i.key === 'agent').value, 'recorded before classification')
})

test('a zero unknown rate is a figure, not missing data', () => {
  const z = coverageFigure({ total: 41, legacy: 0, judged: 41, unknown: 0, unknown_rate: 0, unknown_reasons: {} })
  assert.equal(z.value, '100% decided')
  assert.equal(z.sub, '0 of 41 classifiable runs unknown')
  assert.equal(z.tone, 'text-white')
  assert.deepEqual(z.reasons, [])
  // the live 24h counts: 41 subagent + 1 human, none unknown, no legacy
  assert.equal(coverageFigure({ total: 42, legacy: 0, judged: 42, unknown: 0, unknown_rate: 0, by_origin: { subagent: 41, human: 1 }, unknown_reasons: {} }).value, '100% decided')
  // counts missing from an older/odd answer never print 'undefined'
  assert.doesNotMatch(coverageFigure({}).sub, /undefined|NaN/)
})

test('the proxy row lists each routed upstream with its health (plan 2026-11-08 S7)', () => {
  const d = { upstreams: [
    { id: 'anthropic', host: 'api.anthropic.com', family: 'anthropic', circuit: 'closed', last_error_class: null, refusal: null },
    { id: 'openai', host: 'api.openai.com', family: 'openai_responses', circuit: 'open', last_error_class: 'ConnectionRefusedError', refusal: null },
    { id: 'chatgpt', host: 'chatgpt.com', family: 'openai_responses', circuit: 'closed', last_error_class: null, refusal: 'provider_disabled' },
  ] }
  assert.deepEqual(detailLines({ id: 'proxy', detail: d }, NOW), [
    'Upstream anthropic (api.anthropic.com, anthropic): healthy',
    'Upstream openai (api.openai.com, openai_responses): unavailable (circuit open), last error ConnectionRefusedError',
    'Upstream chatgpt (chatgpt.com, openai_responses): refused (provider_disabled)',
  ])
  assert.deepEqual(detailLines({ id: 'proxy', detail: {} }, NOW), [])
})
