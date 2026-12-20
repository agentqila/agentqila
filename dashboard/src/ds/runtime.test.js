import test from 'node:test'
import assert from 'node:assert/strict'
import {
  HOST_BADGE, PLACEMENTS, agoText, changeNotice, embeddedSnippets, formFromRuntime, formProblem, hostRows, hostState, hostsSummary,
  leaseProblem, leaseText, placementLine, runtimePatch, ttlProblem, ttlText, usdToMicros,
} from './runtime.js'
import { containsProviderKey } from './snippets.js'

const NOW = Date.parse('2026-10-23T12:00:00Z')

test('each placement has a one-line consequence; the proxy-or-embedded one names the tamper limit', () => {
  assert.deepEqual(PLACEMENTS.map(p => p.value), ['proxy_only', 'proxy_or_embedded'])
  for (const p of PLACEMENTS) assert.ok(p.line.length > 20 && !p.line.includes('\n'))
  assert.match(placementLine('proxy_only'), /embedded_not_permitted/)
  assert.match(placementLine('proxy_or_embedded'), /use the proxy to enforce/)
  assert.equal(placementLine('x'), '')
})

test('the form starts from the server answer and defaults to the server defaults', () => {
  assert.deepEqual(formFromRuntime({ placement: 'proxy_or_embedded', bundle_ttl_s: 60, max_lease_micros: 500_000 }),
    { placement: 'proxy_or_embedded', bundle_ttl_s: '60', max_lease_usd: '0.5' })
  assert.deepEqual(formFromRuntime(null), { placement: 'proxy_only', bundle_ttl_s: '120', max_lease_usd: '2' })
})

test('ttl is 30 to 300 whole seconds; the lease cap is dollars with at most six decimals', () => {
  for (const ok of ['30', '120', '300']) assert.equal(ttlProblem(ok), '', ok)
  for (const bad of ['29', '301', '', '1.5', '-5', 'abc']) assert.notEqual(ttlProblem(bad), '', bad)
  for (const ok of ['2', '0.5', '0.000001', '10000000']) assert.equal(leaseProblem(ok), '', ok)
  for (const bad of ['0', '', '-1', '1.1234567', '10000001', 'two']) assert.notEqual(leaseProblem(bad), '', bad)
  assert.equal(formProblem({ bundle_ttl_s: '120', max_lease_usd: '2' }), '')
  assert.notEqual(formProblem({ bundle_ttl_s: '1', max_lease_usd: '2' }), '')
})

test('dollars become whole micros without float drift', () => {
  assert.equal(usdToMicros('2'), 2_000_000)
  assert.equal(usdToMicros('0.1'), 100_000)
  assert.equal(usdToMicros('0.000001'), 1)
  assert.equal(usdToMicros('1.234567'), 1_234_567)
})

test('a patch carries only what changed', () => {
  const cur = { placement: 'proxy_only', bundle_ttl_s: 120, max_lease_micros: 2_000_000 }
  assert.deepEqual(runtimePatch(cur, formFromRuntime(cur)), {})
  assert.deepEqual(runtimePatch(cur, { placement: 'proxy_or_embedded', bundle_ttl_s: '120', max_lease_usd: '2' }),
    { placement: 'proxy_or_embedded' })
  assert.deepEqual(runtimePatch(cur, { placement: 'proxy_only', bundle_ttl_s: '60', max_lease_usd: '1.5' }),
    { bundle_ttl_s: 60, max_lease_micros: 1_500_000 })
})

test('the notice after a change states the 15 second bound for a switch off', () => {
  assert.equal(changeNotice({}), '')
  assert.match(changeNotice({ placement: 'proxy_only' }), /15 seconds/)
  assert.match(changeNotice({ placement: 'proxy_or_embedded' }), /can now fetch/)
  assert.match(changeNotice({ bundle_ttl_s: 60 }), /next policy check/)
})

test('text helpers', () => {
  assert.equal(ttlText(120), '2 min')
  assert.equal(ttlText(90), '90 s')
  assert.equal(ttlText('x'), '—')
  assert.equal(leaseText(2_000_000), '$2.00')
  assert.equal(agoText('2026-10-23T11:59:30Z', NOW), '30 s ago')
  assert.equal(agoText('2026-10-23T11:00:00Z', NOW), '1 h ago')
  assert.equal(agoText('2026-10-20T12:00:00Z', NOW), '3 d ago')
  assert.equal(agoText(null, NOW), '—')
})

test('hosts: state by last seen, rows with counts, summary', () => {
  const hosts = [
    { host_id: 'host_aaaaaaaaaaaaaaaa', sdk_language: 'python', sdk_version: '0.2.0', last_seen: '2026-10-23T11:58:00Z',
      records_accepted: 12, records_refused: 1, records_dropped: 0, lease_grants: 3 },
    { host_id: 'host_bbbb', sdk_language: 'node', sdk_version: '', last_seen: '2026-10-22T20:00:00Z' },
    { host_id: 'host_cccc', sdk_language: 'node', last_seen: 'bad' },
  ]
  assert.deepEqual(hosts.map(h => hostState(h, NOW)), ['active', 'idle', 'inactive'])
  const rows = hostRows(hosts, NOW)
  assert.equal(rows[0].short, 'host_aaaaaaaaa')
  assert.equal(rows[0].sdk, 'python/0.2.0')
  assert.equal(rows[1].sdk, 'node')
  assert.deepEqual([rows[0].records, rows[0].refused, rows[0].leases, rows[1].records], [12, 1, 3, 0])
  assert.equal(hostsSummary(rows), '3 hosts, 1 active in the last 5 minutes.')
  assert.equal(hostsSummary([]), 'No embedded host has connected yet.')
  assert.deepEqual(hostRows(null, NOW), [])
})

test('embedded snippets use placeholders, never a token or a provider key', () => {
  const s = embeddedSnippets('https://cc.example.com')
  assert.deepEqual(s.map(x => x.id), ['embedded-python', 'embedded-node'])
  for (const x of s) {
    assert.ok(x.text.includes('${CC_TOKEN}'), x.id)
    assert.ok(x.text.includes('https://cc.example.com'), x.id)
    assert.equal(containsProviderKey(x.text), false, x.id)
    assert.doesNotMatch(x.text, /ccwt_/)
  }
  assert.match(s[0].text, /Runtime\.from_env\(\)/)
  assert.match(s[0].text, /acting_as\(user_token=/)
  assert.match(s[1].text, /Runtime\.fromEnv\(\)/)
  assert.match(s[1].text, /actingAs\(\{ userToken/)
  assert.deepEqual(embeddedSnippets('https://sk-ant-abcdefghijkl.example.com'), [])
})

test('every host state has a badge', () => {
  for (const s of ['active', 'idle', 'inactive']) assert.ok(HOST_BADGE[s].status && HOST_BADGE[s].label, s)
})
