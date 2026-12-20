import test from 'node:test'
import assert from 'node:assert/strict'
import { routingStatus, clientStatus, lastRequest, clientRows, upstreamView, HOW_TO, windowLabel } from './routing.js'

const base = (over = {}) => ({
  available: true, proxy: { reachable: true }, default_applied: false,
  table: { file_configured: false, file_name: null, from_file: false, matches_proxy: true, last_audit: null },
  clients: [
    { id: 'claude_code', source: 'built_in', level: 'O2', content_storage: true, debug_logs: true, prompt_scoring: 'workspace',
      tools: { mode: 'gate', additional_tools: 'gate', allow: 0 }, mcp: { mode: 'deny', servers: 0 }, agents: { reach: 'none', max_depth: 0, peers: 'none' },
      upstream: 'anthropic', auth: 'passthrough', match: { routes: ['/v1/messages'], user_agent: ['claude-cli'] }, activity: { recent: 3, last_seen: 100 } },
    { id: 'codex', source: 'built_in', level: 'O0', content_storage: null, tools: {}, mcp: {}, agents: {}, upstream: 'openai', auth: null,
      match: { routes: ['/v1/responses'], user_agent: ['codex'] }, activity: { recent: 0, last_seen: null } },
    { id: 'default', source: 'built_in', applies: false, level: 'O0', tools: { mode: 'deny_all' }, mcp: {}, agents: {}, match: { routes: [], user_agent: [] }, activity: null },
  ],
  routing: { mode: 'single', single: { host: 'api.anthropic.com', from: 'dashboard_environment' }, codex_routed: false },
  ...over,
})

test('status line: facts only, no file or env names; single mode says Codex is not routed', () => {
  const s = routingStatus(base())
  assert.equal(s.text, '2 clients · 1 provider · Codex is not routed (one provider for every request)')
  assert.equal(s.tone, 'warn')
  for (const d of [base(), base({ table: { from_file: true, file_name: 'clients.json' } })]) {
    assert.ok(!/CC_CLIENTS_FILE|clients\.json|CC_UPSTREAM/.test(routingStatus(d).text))
  }
})

test('status line: all healthy, a provider off or failing in words, proxy not reachable', () => {
  const up = (rows) => base({ routing: { mode: 'routed', codex_routed: true, upstreams: rows, refused: { count: 0, reasons: {} } } })
  const a = { id: 'anthropic', enabled: true, circuit: 'closed' }, o = { id: 'openai', enabled: true, circuit: 'closed' }
  assert.deepEqual(routingStatus(up([a, o, { id: 'chatgpt', enabled: true, circuit: 'closed' }])), { text: '2 clients · 3 providers · all healthy', tone: 'ok' })
  const off = routingStatus(up([a, o, { id: 'chatgpt', enabled: false, circuit: 'closed' }]))
  assert.equal(off.text, '2 clients · 3 providers · chatgpt provider is off'); assert.equal(off.tone, 'warn')
  const open = routingStatus(up([a, { ...o, circuit: 'open' }]))
  assert.match(open.text, /openai provider is failing/); assert.equal(open.tone, 'bad')
  const down = routingStatus(base({ proxy: { reachable: false }, routing: { mode: 'unknown', codex_routed: null } }))
  assert.equal(down.text, '2 clients · 1 provider · proxy not reachable')
  assert.equal(routingStatus({ available: false, reason: 'client_table_unreadable' }), null)
  assert.equal(routingStatus(null), null)
})

test('client status: Active, Idle or Never used; last request is relative with the absolute time as a title', () => {
  assert.equal(clientStatus({ last_seen: 1000 }, 1100), 'Active')
  assert.equal(clientStatus({ last_seen: 1000 }, 1000 + 7200), 'Idle')
  assert.equal(clientStatus({ last_seen: null }, 1000), 'Never used')
  assert.deepEqual(lastRequest({ lastSeen: '5m ago', lastSeenAt: '2026-01-01 00:00:00' }), { text: '5m ago', title: '2026-01-01 00:00:00' })
  assert.deepEqual(lastRequest({ lastSeen: '—', lastSeenAt: '—' }), { text: '—', title: '' })
})

test('client rows: unknown is a dash, never invented; the default says whether it applies', () => {
  const rows = clientRows(base())
  const cc = rows.find((r) => r.id === 'claude_code')
  assert.equal(cc.source, 'Built-in'); assert.equal(cc.storage, 'allowed'); assert.equal(cc.matchText, 'route /v1/messages; user agent claude-cli')
  assert.equal(cc.recent, '3')
  const cx = rows.find((r) => r.id === 'codex')
  assert.equal(cx.storage, '—'); assert.equal(cx.auth, '—'); assert.equal(cx.recent, '0'); assert.equal(cx.lastSeen, '—')
  const d = rows.find((r) => r.id === 'default')
  assert.match(d.matchText, /unmatched requests keep the global behaviour/); assert.equal(d.recent, '—')
  assert.equal(d.tools, 'deny_all')
})

test('upstream view: rows, refusals and the Codex note', () => {
  const single = upstreamView(base())
  assert.equal(single.mode, 'single'); assert.match(single.note, /one global upstream \(CC_UPSTREAM\): api\.anthropic\.com/)
  assert.match(single.codex, /Not routed/); assert.match(single.codex, /docs\/codex\.md/)
  assert.match(single.note, /from the dashboard's environment: the proxy may run with a different value/)
  assert.match(single.codex, /Configure an OpenAI API row/)
  assert.match(single.codex, /shared port 8760/)
  assert.match(single.codex, /ChatGPT account row in Upstreams/)
  assert.equal(windowLabel({ activity_window: { requests: 7 } }), "the proxy's last 7 requests")
  assert.equal(windowLabel({}), "the proxy's recent requests")
  const routed = upstreamView(base({ routing: { mode: 'routed', codex_routed: true, issues: [],
    upstreams: [{ id: 'openai', family: 'openai_responses', host: null, enabled: false, circuit: 'open', last_error_class: 'ConnectionRefusedError', refusal: 'gateway_host' }],
    refused: { count: 1, reasons: { gateway_host: 1 } } } }))
  assert.equal(routed.rows[0].host, '—'); assert.equal(routed.rows[0].enabled, 'no'); assert.equal(routed.refused, '1 refused: gateway_host (1)')
  assert.equal(routed.codex, '')
  assert.ok(HOW_TO.commands.includes('aq config show --client codex'))
  assert.ok(HOW_TO.commands.some((c) => c.startsWith('aq config check')))
})

test('unknown item notices: forwarded and refused lines, first-seen versions, nothing without the block', async () => {
  const { unknownItemNotices } = await import('./routing.js')
  assert.deepEqual(unknownItemNotices({}), [])
  const d = { unknown_items: { items: [
    { type: 'agent_message', action: 'forwarded', client: 'codex', client_version: '0.167.0', last_seen: 2 },
    { type: 'tool_search_call', action: 'refused', client: 'codex', client_version: '0.167.0', last_seen: 1 },
  ], versions: [{ client: 'codex', client_version: '0.168.0', first_seen: 3 }] } }
  const t = unknownItemNotices(d).map((n) => n.text)
  assert.deepEqual(t, [
    'New item type from Codex 0.167.0: agent_message - forwarded after scanning',
    'New item type from Codex 0.167.0: tool_search_call - refused; set Unknown items to scan_and_forward in the Codex profile',
    'Codex 0.168.0 seen for the first time',
  ])
})
