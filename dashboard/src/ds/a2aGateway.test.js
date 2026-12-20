import test from 'node:test'
import assert from 'node:assert/strict'
import { agentBody, agentRows, agentStatus, assetOptions, callText, callerText, callerWorkspaces, cardUrlError,
  clientSnippets, gatewayUrl, headerError, intError, probeOk, probeText, refError, reviewModel, reviewSummary,
  workspaceRows } from './a2aGateway.js'
import { badgeTone } from './badges.js'

const D = 'a'.repeat(64)
const E = 'b'.repeat(64)

test('refError: a reference passes, a secret value does not', () => {
  for (const ok of ['', '  ', 'env:CC_A2A_SECRET_PLANNER', 'file:/run/secrets/planner']) assert.equal(refError(ok), null, ok)
  for (const bad of ['ghp_' + 'a'.repeat(36), 'Bearer abc', 'env:PATH', 'env:CC_A2A_SECRET_', 'env:CC_MCP_SECRET_X', 'file:', 'file:a b']) {
    assert.match(refError(bad), /secret value is refused/, String(bad))
  }
  assert.ok(refError(12))
})

test('card URL, header and number checks', () => {
  assert.equal(cardUrlError('https://agent.example.com/.well-known/agent-card.json'), null)
  assert.equal(cardUrlError(''), 'Required')
  assert.equal(cardUrlError('http://agent.example.com/.well-known/agent-card.json'), 'An https:// URL')
  assert.equal(cardUrlError('https://u@agent.example.com/.well-known/agent-card.json'), 'An https:// URL')
  assert.match(cardUrlError('https://agent.example.com/card.json'), /ends with/)
  assert.equal(headerError(''), null)
  assert.equal(headerError('X-Api-Key'), null)
  assert.ok(headerError('X Api'))
  assert.equal(intError('', 15, 3600), null)
  assert.equal(intError('60', 15, 3600), null)
  assert.ok(intError('5', 15, 3600))
  assert.ok(intError('1.5', 1, 7))
})

test('agentBody: a create sends the asset; an edit only what changed (never an untouched reference)', () => {
  const v = { asset_id: 'asset_1', card_url: ' https://a.example.com/.well-known/agent-card.json ', credential_ref: '',
    credential_header: '', probe_ttl_s: '60', max_depth: '3', caller_rpm: '', caller_open_tasks: '8', delegation: true,
    allow_binary_parts: false, forward_identity: 'cc_jwt', subject: 'pairwise' }
  assert.deepEqual(agentBody(v), { asset_id: 'asset_1', card_url: 'https://a.example.com/.well-known/agent-card.json',
    credential_ref: null, credential_header: null, probe_ttl_s: 60, max_depth: 3, caller_open_tasks: 8, delegation: true,
    allow_binary_parts: false, forward_identity: 'cc_jwt', subject: 'pairwise' })
  const prev = { card_url: 'https://a.example.com/.well-known/agent-card.json', credential_ref: 'env:CC_A2A_SECRET_A',
    credential_header: null, probe_ttl_s: 60, max_depth: 3, caller_rpm: 60, caller_open_tasks: 8, delegation: false,
    allow_binary_parts: false, forward_identity: 'none', subject: 'pairwise' }
  const same = { ...prev, credential_ref: 'env:CC_A2A_SECRET_A', probe_ttl_s: '60', max_depth: '3', caller_rpm: '60',
    caller_open_tasks: '8' }
  assert.deepEqual(agentBody(same, prev), {})
  assert.deepEqual(agentBody({ ...same, max_depth: '2', delegation: true }, prev), { max_depth: 2, delegation: true })
  assert.deepEqual(agentBody({ ...same, credential_ref: '' }, prev), { credential_ref: null })
  // an unknown choice is never sent
  assert.equal('forward_identity' in agentBody({ ...same, forward_identity: 'token' }, prev), false)
})

test('probe words: only "observed" is a success; an unknown code reads as a failure', () => {
  assert.ok(probeOk('observed'))
  for (const c of ['not_recorded', 'agent_unavailable', 'upstream_credential_unavailable', 'x']) assert.ok(!probeOk(c), c)
  assert.match(probeText('agent_unavailable'), /stays pending/)
  assert.match(probeText('upstream_credential_unavailable'), /credential reference/)
  assert.match(probeText('something_new'), /stays pending/)
  assert.equal(probeText(''), '')
})

test('agent status words and badge tones; caller words', () => {
  assert.deepEqual(agentStatus('quarantined'), { status: 'quarantined', label: 'quarantined: card changed' })
  assert.deepEqual(agentStatus({ status: 'disabled' }), { status: 'disabled', label: 'disabled' })
  assert.deepEqual(agentStatus('toString'), { status: 'unknown', label: 'unknown' })
  assert.equal(badgeTone('quarantined'), 'danger')
  assert.equal(badgeTone('approved'), 'success')
  assert.equal(callerText({ enabled: true, credentials: 1 }), 'caller · 1 credential')
  assert.equal(callerText({ enabled: true, credentials: 2 }), 'caller · 2 credentials')
  assert.equal(callerText({ enabled: false, credentials: 0 }), 'not a caller')
  assert.equal(callerText(null), 'not a caller')
})

test('agentRows: quarantined first, location from the assets; assetOptions: unregistered agent assets only', () => {
  const assets = [{ asset_id: 'a1', name: 'planner', catalog: 'Finance', namespace: 'Payments', registered: true, workspaces: [{ id: 'ws_a', name: 'A' }] },
    { asset_id: 'a2', name: 'helper', catalog: 'Finance', namespace: 'Payments', registered: false, workspaces: [] },
    { asset_id: 'a3', name: 'bad name', catalog: 'Finance', namespace: 'Payments', registered: false, workspaces: [] }]
  const rows = agentRows([{ agent_id: 'x1', asset_id: 'a1', name: 'planner', status: 'approved', caller: { enabled: true, credentials: 1 } },
    { agent_id: 'x2', asset_id: 'a2', name: 'helper', status: 'quarantined' }, null], assets)
  assert.deepEqual(rows.map(r => [r.name, r.badge, r.location, r.caller_label]), [
    ['helper', 'quarantined', 'Finance › Payments', 'not a caller'], ['planner', 'approved', 'Finance › Payments', 'caller · 1 credential']])
  assert.deepEqual(assetOptions(assets), [{ value: 'a2', label: 'helper (Finance › Payments)' }])
  assert.deepEqual(callerWorkspaces(assets, 'a1'), [{ value: 'ws_a', label: 'A' }])
  assert.deepEqual(callerWorkspaces(assets, 'nope'), [])
})

const OBSERVED = { name: 'Planner', skills: [{ id: 'plan', name: 'Plan', description: 'plans v2' }, { id: 'wire', name: 'Wire', description: 'moves money' }],
  supportedInterfaces: [{ url: 'https://a.example.com/a2a', protocolBinding: 'JSONRPC', protocolVersion: '1.0' }] }
const APPROVED = { name: 'Planner', skills: [{ id: 'plan', name: 'Plan', description: 'plans' }, { id: 'old', name: 'Old', description: '' }] }
const DIFF = { changed: true, skills: { added: ['wire'], removed: ['old'], changed: ['plan'] },
  extended_skills: { added: [], removed: [], changed: [] }, security_schemes: { added: ['oauth'], removed: [], changed: [] },
  extensions: { added: [], removed: [], changed: [] }, endpoint_changed: true, interfaces_changed: true,
  capabilities_changed: false, provider_changed: false, name_changed: false, description_changed: false,
  version_changed: false, modes_changed: false, extended_changed: false, other_changed: false, security_requirements_changed: false }

test('reviewModel: skills marked against the approved card, removed skills, flags, the full card, the digest to approve', () => {
  const m = reviewModel({ status: 'quarantined', approved_digest: E, observed_digest: D, approved: APPROVED, observed: OBSERVED,
    diff: DIFF, signed: false })
  assert.deepEqual(m.skills.map(s => [s.id, s.change]), [['plan', 'changed'], ['wire', 'added']])
  assert.equal(m.skills[0].approved_description, 'plans')
  assert.deepEqual(m.removed, [{ id: 'old', name: 'Old' }])
  assert.deepEqual(m.security_schemes.added, ['oauth'])
  assert.deepEqual(m.flags, ['endpoint moved', 'interfaces'])
  assert.equal(m.digest, D)
  assert.ok(m.canApprove && !m.approved && !m.first)
  assert.match(m.card, /"wire"/)
  assert.equal(reviewSummary(m), 'Changes since the approved card: 1 skill added, 1 skill changed, 1 removed, security schemes changed, endpoint moved, interfaces.')
})

test('reviewModel: a first approval, an approved card, no observation, a disabled agent, a bad digest', () => {
  const first = reviewModel({ status: 'pending', approved_digest: null, observed_digest: D, approved: null,
    observed: OBSERVED, diff: { ...DIFF, skills: { added: ['plan', 'wire'], removed: [], changed: [] } } })
  assert.ok(first.first && first.canApprove)
  assert.deepEqual(first.flags, [])
  assert.equal(reviewSummary(first), 'First approval: 2 skills added.')
  const same = reviewModel({ status: 'approved', approved_digest: D, observed_digest: D, approved: OBSERVED, observed: OBSERVED,
    diff: { changed: false, skills: { added: [], removed: [], changed: [] } } })
  assert.ok(same.approved && !same.canApprove)
  assert.equal(reviewSummary(same), 'This is the approved card.')
  const none = reviewModel({ status: 'pending', observed_digest: null })
  assert.equal(none.digest, null)
  assert.ok(!none.canApprove)
  assert.equal(reviewSummary(none), 'No observation yet. Probe the agent first.')
  assert.ok(!reviewModel({ status: 'disabled', observed_digest: D, observed: OBSERVED }).canApprove)
  assert.equal(reviewModel({ status: 'pending', observed_digest: D.toUpperCase() }).digest, null)
  assert.deepEqual(reviewModel(null).skills, [])
})

test('gatewayUrl: the proxy URL + an /a2a/ path; nothing without either', () => {
  assert.equal(gatewayUrl('https://cc.example.com/', '/a2a/ws_fin/planner'), 'https://cc.example.com/a2a/ws_fin/planner')
  assert.equal(gatewayUrl('https://cc.example.com', '/a2a/ws_fin/planner/.well-known/agent-card.json'),
    'https://cc.example.com/a2a/ws_fin/planner/.well-known/agent-card.json')
  assert.equal(gatewayUrl('', '/a2a/ws_fin/planner'), '')
  assert.equal(gatewayUrl('https://cc.example.com', 'https://evil.example.com/a2a/ws_fin/x'), '')
  assert.equal(gatewayUrl('https://cc.example.com', '/mcp/ws_fin/x'), '')
})

test('clientSnippets: ${CC_TOKEN}, never a token; none for a name that is not an agent name', () => {
  const s = clientSnippets('planner', 'https://cc.example.com/a2a/ws_fin/planner', 'https://cc.example.com/a2a/ws_fin/planner/.well-known/agent-card.json')
  assert.deepEqual(s.map(x => x.id), ['card', 'send', 'env'])
  for (const x of s) {
    assert.match(x.text, /\$\{CC_TOKEN\}/, x.id)
    assert.ok(!/ccwt_|cca2a_|sp_access/.test(x.text), x.id)
  }
  assert.match(s[1].text, /"method":"SendMessage"/)
  assert.match(s[1].text, /A2A-Version: 1\.0/)
  assert.deepEqual(clientSnippets('planner', 'https://cc.example.com/a2a/ws_fin/planner').map(x => x.id), ['send', 'env'])
  assert.deepEqual(clientSnippets('bad name', 'https://x'), [])
  assert.deepEqual(clientSnippets('planner', ''), [])
})

test('workspaceRows: location is catalog › schema from the server, empty when not sent', () => {
  const rows = workspaceRows({ agents: [
    { agent_id: 'x1', name: 'planner', status: 'approved', url: '/a', catalog_name: 'Finance', namespace_name: 'Payments' },
    { agent_id: 'x2', name: 'helper', status: 'approved', url: '/b', catalog_name: 'Finance', namespace_name: null },
    { agent_id: 'x3', name: 'other', status: 'approved', url: '/c' }] }, '')
  assert.deepEqual(rows.map(r => r.location), ['Finance › Payments', 'Finance', ''])
})

test('workspaceRows: the call verdict in words, full URLs with the proxy URL', () => {
  const answer = { agents: [
    { agent_id: 'x1', name: 'planner', status: 'approved', url: '/a2a/ws_fin/planner',
      card_path: '/a2a/ws_fin/planner/.well-known/agent-card.json', may_call: true, reason: null },
    { agent_id: 'x2', name: 'helper', status: 'pending', url: '/a2a/ws_fin/helper',
      card_path: '/a2a/ws_fin/helper/.well-known/agent-card.json', may_call: false, reason: 'agent_pending' },
    { agent_id: 'x3', name: 'other', status: 'approved', url: '/a2a/ws_fin/other', may_call: 'yes', reason: 'no_grant' }] }
  const rows = workspaceRows(answer, 'https://cc.example.com')
  assert.deepEqual(rows.map(r => [r.name, r.may_call, r.call_label]), [['planner', true, 'you may call it'],
    ['helper', false, 'not callable — card not approved yet'], ['other', false, 'not callable — no grant (read needed)']])
  assert.equal(rows[0].full_url, 'https://cc.example.com/a2a/ws_fin/planner')
  assert.equal(rows[0].full_card_url, 'https://cc.example.com/a2a/ws_fin/planner/.well-known/agent-card.json')
  assert.equal(workspaceRows(answer, '')[0].full_url, '')
  assert.deepEqual(workspaceRows(null, 'x'), [])
  assert.equal(callText({ may_call: false, reason: 'future_code' }), 'not callable — future_code')
})
