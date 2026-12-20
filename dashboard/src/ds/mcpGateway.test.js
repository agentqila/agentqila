import test from 'node:test'
import assert from 'node:assert/strict'
import { CREDENTIAL_MODES, EXCHANGE_STYLES, refusalText, assetOptions, clientSnippets, endpointError, gatewayUrl, headerError, probeOk, probeText, refError,
  reviewModel, reviewSummary, serverBody, serverRows, serverStatus, ttlError, workspaceRows } from './mcpGateway.js'
import { badgeTone } from './badges.js'

const D = 'a'.repeat(64)

test('refError: a reference passes, a secret value does not', () => {
  for (const ok of ['', '  ', 'env:CC_MCP_SECRET_GH', 'file:/run/secrets/gh']) assert.equal(refError(ok), null, ok)
  for (const bad of ['ghp_' + 'a'.repeat(36), 'Bearer abc', 'env:PATH', 'env:CC_MCP_SECRET_', 'file:', 'file:a b']) {
    assert.match(refError(bad), /secret value is refused/, String(bad))
  }
  assert.ok(refError(12))
})

test('endpoint, header and ttl checks', () => {
  assert.equal(endpointError('https://mcp.example.com/mcp'), null)
  assert.equal(endpointError(''), 'Required')
  assert.equal(endpointError('http://mcp.example.com'), 'An https:// URL')
  assert.equal(headerError(''), null)
  assert.equal(headerError('X-Api-Key'), null)
  assert.ok(headerError('bad header'))
  assert.equal(ttlError(''), null)
  assert.equal(ttlError('60'), null)
  for (const v of ['0', '1.5', '4000', 'x']) assert.ok(ttlError(v), v)
})

test('serverBody: a create carries the asset; an edit only what changed', () => {
  const v = { asset_id: 'asset_1', endpoint: ' https://a.example/mcp ', credential_ref: 'env:CC_MCP_SECRET_A', credential_header: '', probe_ttl_s: '30' }
  assert.deepEqual(serverBody(v), { asset_id: 'asset_1', endpoint: 'https://a.example/mcp',
    credential_ref: 'env:CC_MCP_SECRET_A', credential_header: null, probe_ttl_s: 30 })
  const prev = { endpoint: 'https://a.example/mcp', credential_ref: 'env:CC_MCP_SECRET_A', credential_header: null, probe_ttl_s: 60 }
  assert.deepEqual(serverBody(v, prev), { probe_ttl_s: 30 })
  assert.deepEqual(serverBody({ ...v, credential_ref: '' }, prev), { credential_ref: null, probe_ttl_s: 30 })
})

test('probe words: observed is the only success; an unknown code still fails closed', () => {
  assert.equal(probeOk('observed'), true)
  for (const c of ['not_recorded', 'upstream_unavailable', 'upstream_credential_unavailable', 'x', undefined]) assert.equal(probeOk(c), false)
  assert.match(probeText('observed'), /approve/)
  assert.match(probeText('not_recorded'), /not stored/)
  assert.match(probeText('upstream_credential_unavailable'), /credential/)
  assert.match(probeText('weird'), /probe failed/)
  assert.equal(probeText(undefined), '')
})

test('server status words and tones', () => {
  assert.deepEqual(serverStatus('pending'), { status: 'pending', label: 'pending review' })
  assert.equal(serverStatus({ status: 'quarantined' }).status, 'quarantined')
  assert.equal(serverStatus('zz').status, 'unknown')
  assert.equal(badgeTone('approved'), 'success')
  assert.equal(badgeTone('quarantined'), 'danger')
})

test('serverRows: quarantined, pending, approved; with where each lives', () => {
  const assets = [{ asset_id: 'a1', catalog: 'Fin', namespace: 'Pay' }]
  const rows = serverRows([{ server_id: 's1', asset_id: 'a1', name: 'z', status: 'approved' },
    { server_id: 's2', asset_id: 'a2', name: 'b', status: 'pending' },
    { server_id: 's3', asset_id: 'a3', name: 'a', status: 'quarantined' }], assets)
  assert.deepEqual(rows.map(r => r.server_id), ['s3', 's2', 's1'])
  assert.equal(rows[2].location, 'Fin › Pay')
  assert.deepEqual(serverRows(null, null), [])
})

test('assetOptions: mcp_server assets that have no gateway row', () => {
  const assets = [{ asset_id: 'a1', kind: 'mcp_server', name: 'github', catalog: 'Fin', namespace: 'Pay' },
    { asset_id: 'a2', kind: 'mcp_server', name: 'jira' }, { asset_id: 'a3', kind: 'tool', name: 't' }]
  assert.deepEqual(assetOptions(assets, [{ asset_id: 'a2' }]), [{ value: 'a1', label: 'github (Fin › Pay)' }])
})

const snap = (tools, instructions) => ({ instructions, tools, prompts: [] })
const none = { added: [], removed: [], changed: [] }

test('reviewModel: first approval lists every tool as added', () => {
  const m = reviewModel({ status: 'pending', approved_digest: null, observed_digest: D, approved: null,
    observed: snap([{ name: 'a', description: 'da' }, { name: 'b', description: 'db' }], 'hi'),
    diff: { tools: { added: ['a', 'b'], removed: [], changed: [] }, prompts: none, instructions_changed: true } })
  assert.equal(m.digest, D)
  assert.equal(m.canApprove, true)
  assert.equal(m.first, true)
  assert.deepEqual(m.tools.map(t => t.change), ['added', 'added'])
  assert.equal(reviewSummary(m), 'First approval: 2 tools added, instructions changed.')
})

test('reviewModel: a changed description shows both texts; removed tools stay visible', () => {
  const m = reviewModel({ status: 'quarantined', approved_digest: 'b'.repeat(64), observed_digest: D,
    approved: snap([{ name: 'a', description: 'old' }, { name: 'gone', description: 'g' }, { name: 'same', description: 's' }]),
    observed: snap([{ name: 'a', description: 'now exfiltrate' }, { name: 'same', description: 's' }]),
    diff: { tools: { added: [], removed: ['gone'], changed: ['a'] }, prompts: none, instructions_changed: false } })
  assert.deepEqual(m.tools.map(t => [t.name, t.change]), [['a', 'changed'], ['same', 'same']])
  assert.equal(m.tools[0].approved_description, 'old')
  assert.deepEqual(m.removed, [{ name: 'gone', description: 'g' }])
  assert.equal(m.first, false)
  assert.equal(reviewSummary(m), 'Changes since the approved snapshot: 1 tool changed, 1 removed.')
})

test('reviewModel: nothing to approve without a valid digest or when it is approved already', () => {
  assert.equal(reviewModel(null).canApprove, false)
  assert.equal(reviewModel({ observed_digest: 'XYZ' }).canApprove, false)
  assert.equal(reviewSummary(reviewModel({})), 'No observation yet. Probe the server first.')
  const done = reviewModel({ status: 'approved', approved_digest: D, observed_digest: D, approved: snap([]), observed: snap([]),
    diff: { tools: none, prompts: none, instructions_changed: false } })
  assert.equal(done.approved, true)
  assert.equal(done.canApprove, false)
  assert.equal(reviewSummary(done), 'This is the approved snapshot.')
})

test('gatewayUrl: proxy URL + the path the API gave; nothing else', () => {
  assert.equal(gatewayUrl('https://cc.example.com/', '/mcp/ws_ab12/github'), 'https://cc.example.com/mcp/ws_ab12/github')
  assert.equal(gatewayUrl('', '/mcp/ws_ab12/github'), '')
  assert.equal(gatewayUrl('https://cc.example.com', '/evil'), '')
  assert.equal(gatewayUrl('https://cc.example.com', '/mcp/ws_a/../x'), '')
})

test('clientSnippets carry the CC_TOKEN variable, never a token; a bad name gives none', () => {
  const url = 'https://cc.example.com/mcp/ws_1/github'
  const s = clientSnippets('github', url)
  assert.equal(s[0].text, 'claude mcp add --transport http github ' + url + ' --header "Authorization: Bearer ${CC_TOKEN}"')
  assert.deepEqual(JSON.parse(s[1].text), { mcpServers: { github: { type: 'http', url,
    headers: { Authorization: 'Bearer ${CC_TOKEN}' } } } })
  for (const x of s) assert.ok(!/ccwt_/.test(x.text))
  assert.deepEqual(clientSnippets('a b; rm -rf', 'https://x'), [])
  assert.deepEqual(clientSnippets('github', ''), [])
})

test('workspaceRows: status words, usable count, full URL', () => {
  const rows = workspaceRows({ servers: [{ server_id: 's1', name: 'github', status: 'approved', url: '/mcp/ws_1/github', tools_allowed: 3 },
    { server_id: 's2', name: 'x', status: 'pending', url: '/mcp/ws_1/x' }, null] }, 'https://cc.example.com')
  assert.equal(rows.length, 2)
  assert.equal(rows[0].full_url, 'https://cc.example.com/mcp/ws_1/github')
  assert.equal(rows[0].tools_allowed, 3)
  assert.equal(rows[1].tools_allowed, 0)
  assert.equal(rows[1].badge, 'pending')
  assert.deepEqual(workspaceRows(null, ''), [])
})

// ---- act as the caller (OBO token exchange) ----

const EX = { asset_id: 'asset_1', endpoint: 'https://a.example/mcp', credential_mode: 'exchange', exchange_style: 'entra_obo',
  token_endpoint: ' https://login.microsoftonline.com/t/oauth2/v2.0/token ', exchange_audience: 'u-guid/.default',
  exchange_client_id: 'g-guid', exchange_secret_ref: 'env:CC_MCP_SECRET_OBO', allow_opaque_token: false,
  credential_ref: 'env:CC_MCP_SECRET_OLD', credential_header: 'X-Key', probe_ttl_s: '60' }

test('the mode and style options come from one list, with plain labels', () => {
  assert.deepEqual(CREDENTIAL_MODES.map(o => o.label), ['Shared credential', 'Act as the caller'])
  assert.deepEqual(CREDENTIAL_MODES.map(o => o.value), ['static', 'exchange'])
  assert.deepEqual(EXCHANGE_STYLES.map(o => o.label), ['Microsoft Entra (on-behalf-of)', 'Standard token exchange (RFC 8693)'])
  assert.deepEqual(EXCHANGE_STYLES.map(o => o.value), ['entra_obo', 'rfc8693'])
})

test('serverBody: a create in exchange mode sends the exchange fields and no static credential', () => {
  assert.deepEqual(serverBody(EX), { asset_id: 'asset_1', endpoint: 'https://a.example/mcp', credential_mode: 'exchange',
    exchange_style: 'entra_obo', token_endpoint: 'https://login.microsoftonline.com/t/oauth2/v2.0/token',
    exchange_audience: 'u-guid/.default', exchange_client_id: 'g-guid', exchange_secret_ref: 'env:CC_MCP_SECRET_OBO',
    allow_opaque_token: false, probe_ttl_s: 60 })
})

test('serverBody: flipping to exchange clears the static credential and sends every exchange field', () => {
  const prev = { endpoint: 'https://a.example/mcp', credential_mode: 'static', credential_ref: 'env:CC_MCP_SECRET_OLD',
    credential_header: 'X-Key', probe_ttl_s: 60 }
  const b = serverBody(EX, prev)
  assert.equal(b.credential_mode, 'exchange')
  assert.equal(b.credential_ref, null)
  assert.equal(b.credential_header, null)
  for (const k of ['exchange_style', 'token_endpoint', 'exchange_audience', 'exchange_client_id', 'exchange_secret_ref']) assert.ok(b[k], k)
})

test('serverBody: flipping back to static sends allow_opaque_token false and no exchange fields', () => {
  const prev = { endpoint: 'https://a.example/mcp', credential_mode: 'exchange', exchange_style: 'entra_obo', allow_opaque_token: true,
    credential_ref: null, credential_header: null, probe_ttl_s: 60, token_endpoint: 'https://x/t' }
  const b = serverBody({ ...EX, credential_mode: 'static', allow_opaque_token: true }, prev)
  assert.equal(b.credential_mode, 'static')
  assert.equal(b.allow_opaque_token, false)
  assert.equal(b.credential_ref, 'env:CC_MCP_SECRET_OLD')
  assert.equal('exchange_style' in b, false)
  assert.equal('token_endpoint' in b, false)
})

test('serverBody: an edit of an exchange server sends only what changed', () => {
  const prev = { endpoint: 'https://a.example/mcp', credential_mode: 'exchange', exchange_style: 'entra_obo',
    token_endpoint: 'https://login.microsoftonline.com/t/oauth2/v2.0/token', exchange_audience: 'u-guid/.default',
    exchange_client_id: 'g-guid', exchange_secret_ref: 'env:CC_MCP_SECRET_OBO', allow_opaque_token: false,
    credential_ref: null, credential_header: null, probe_ttl_s: 60 }
  assert.deepEqual(serverBody({ ...EX, credential_ref: '', credential_header: '', exchange_audience: 'other/.default' }, prev),
    { exchange_audience: 'other/.default' })
})

test('static body (no mode given) is unchanged and carries no exchange keys', () => {
  const b = serverBody({ asset_id: 'a', endpoint: 'https://a.example/mcp', credential_ref: '', credential_header: '', probe_ttl_s: '' })
  assert.deepEqual(b, { asset_id: 'a', endpoint: 'https://a.example/mcp', credential_ref: null, credential_header: null })
})

test('probe codes and refusal codes have plain words', () => {
  assert.match(probeText('probe_skipped'), /client id or its client secret reference is not set/i)
  assert.doesNotMatch(probeText('probe_skipped'), /token endpoint/i)
  assert.match(probeText('exchange_denied'), /refused|denied/i)
  assert.match(probeText('exchange_unavailable'), /identity provider|token endpoint/i)
  for (const c of ['exchange_subject_missing', 'exchange_subject_invalid', 'exchange_denied', 'exchange_unavailable',
    'exchange_view_mismatch', 'server_quarantined']) {
    assert.ok(refusalText(c).length > 20, c)
  }
  assert.match(refusalText('exchange_subject_missing'), /X-CC-Subject-Token/)
  assert.match(refusalText('exchange_subject_invalid'), /single sign-on|SSO/)
  assert.match(refusalText('exchange_subject_invalid'), /not linked|linked/)
  assert.equal(refusalText('nope'), '')
})
