import test from 'node:test'
import assert from 'node:assert/strict'
import { capabilityRows, configBody, freshnessBadge, provenanceBadge, secondsOptions, stateDisplay, statusLines,
  tokenRefProblem, urlProblem, usedByText } from './capmesh.js'

const OPTIONS = { intervals: [30, 60, 120, 300, 900], max_stale: [300, 900, 1800, 3600], states: [
  { state: 'active', shape: 'circle', tone: 'ok', text: 'Active', effect: 'allow' },
  { state: 'suspended', shape: 'octagon', tone: 'bad', text: 'Suspended in CapMesh (denied in observe and enforce)', effect: 'hard_deny' },
  { state: 'unknown', shape: 'question', tone: 'bad', text: 'Unknown to CapMesh (denied)', effect: 'hard_deny' }] }

test('a token is a reference, never a value', () => {
  assert.equal(tokenRefProblem('env:CC_CAPMESH_TOKEN'), '')
  assert.equal(tokenRefProblem('file:C:\\keys\\cm.key'), '')
  assert.match(tokenRefProblem('cmk_abc_secret'), /never accepted/)
  assert.match(tokenRefProblem('env:lower'), /upper case/)
  assert.match(tokenRefProblem(''), /required/)
})

test('urls: http(s), a host, no user info or query', () => {
  assert.equal(urlProblem('https://capmesh.example'), '')
  assert.equal(urlProblem('http://127.0.0.1:8780'), '')
  assert.notEqual(urlProblem('https://u:p@x'), '')
  assert.notEqual(urlProblem('ftp://x'), '')
  assert.notEqual(urlProblem('https://x/?a=1'), '')
})

test('states are shape + colour + text from the server list; unknown falls back to a denial', () => {
  const s = stateDisplay(OPTIONS, 'suspended')
  assert.equal(s.icon, '⯃'); assert.equal(s.cls, 'text-red-300'); assert.equal(s.hard, true)
  assert.match(s.text, /observe and enforce/)
  assert.equal(stateDisplay(OPTIONS, 'mystery').state, 'unknown')
  assert.equal(stateDisplay(null, 'active').hard, true, 'no options: never shown as allowed')
})

test('dropdowns carry only the server fixed sets', () => {
  assert.deepEqual(secondsOptions(OPTIONS.intervals).map(o => o.label), ['30 s', '1 min', '2 min', '5 min', '15 min'])
  assert.deepEqual(secondsOptions([60, 'x', -1]).map(o => o.value), [60])
})

test('freshness badge and status lines', () => {
  assert.equal(freshnessBadge({ freshness: 'stale' }).cls, 'text-amber-300')
  assert.equal(freshnessBadge(null).text, 'Never synchronised')
  const lines = statusLines({ generation: 7, last_sync_at: '2026-11-16T10:00:00Z', breaker: 'closed', last_error: null,
    counts: { assets: 2, skipped: 1, by_state: { active: 1, suspended: 1 } } })
  assert.deepEqual(lines.map(l => l.value), ['7', '2026-11-16T10:00:00Z', 'closed', '2 (active 1, suspended 1)', '1', 'none'])
  assert.deepEqual(statusLines(null), [{ label: 'CapMesh registry', value: 'not configured' }])
})

test('the config body sends the version and only complete mappings', () => {
  const b = configBody({ url: ' https://x ', token_ref: 'env:T', capmesh_org: 'acme', interval_s: '60', max_stale_s: '900',
    enabled: true, mappings: [{ capmesh_namespace: 'security', namespace_id: 'ns_1', department_id: '' }, { capmesh_namespace: '' }] }, 3)
  assert.deepEqual(b, { url: 'https://x', token_ref: 'env:T', capmesh_org: 'acme', interval_s: 60, max_stale_s: 900, enabled: true,
    allow_degraded: false, mappings: [{ capmesh_namespace: 'security', namespace_id: 'ns_1', department_id: null }], expected_version: 3 })
  assert.equal('expected_version' in configBody({ mappings: [] }), false)
})

test('capability rows: kind, state, evaluation and where-used', () => {
  const rows = capabilityRows({ options: OPTIONS, capabilities: [
    { asset_id: 'cm_1', name: 'scanner', kind: 'mcp_server', version: '1.0.0', state: 'suspended', capmesh_name: 'acme/security/scanner',
      evaluation: { outcome: 'pass', score: 0.7, last_run_at: 1794821818 }, used_by: 2 },
    { asset_id: 'cm_2', name: 'review', kind: 'skill', version: '1.0.0', state: 'active', used_by: 0 }] })
  assert.equal(rows[0].kind, 'MCP server'); assert.equal(rows[0].state.hard, true)
  assert.match(rows[0].evaluation, /^pass · score 0.70 · 2026-/)
  assert.equal(rows[0].used_text, 'used by 2 applications')
  assert.equal(rows[1].evaluation, 'no evaluation yet')
  assert.equal(usedByText(1), 'used by 1 application')
})

test('use-list provenance badge: a clear suspended state', () => {
  assert.equal(provenanceBadge(null), null)
  const s = provenanceBadge({ state: 'suspended', version: '1.0.0', capmesh_name: 'acme/security/scanner' })
  assert.equal(s.suspended, true); assert.match(s.text, /^Suspended in CapMesh/); assert.equal(s.label, 'CapMesh 1.0.0')
  assert.match(provenanceBadge({ state: 'active', stale: true }).text, /CapMesh registry stale/)
  assert.match(provenanceBadge({ state: 'degraded' }).text, /follows the use-list mode/)
})
