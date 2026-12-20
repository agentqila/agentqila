// MCP gateway pages (C3 R3): the pure parts behind Account › Tools › MCP gateway and the workspace gateway URL.
// Nothing here decides access or approval: the server does (an org admin, or manage on the asset; a digest that is
// not the newest observation is 409). This only words the answers, checks the shape of a form before it is sent, and
// builds the client snippets, which carry `${CC_TOKEN}` and never a token.

export const SECRET_ENV_PREFIX = 'CC_MCP_SECRET_'
export const REF_HINT = `env:${SECRET_ENV_PREFIX}<NAME> (an environment variable on the proxy and dashboard hosts) or file:<path inside CC_MCP_SECRETS_DIR>. Never the secret itself.`
const HEADER = /^[A-Za-z0-9-]{1,64}$/
const DIGEST = /^[0-9a-f]{64}$/
const SERVER_NAME = /^[A-Za-z0-9_-]{1,64}$/

// A credential reference (never a value) in the shape the server accepts; '' is allowed (a server with no auth).
export function refError(ref) {
  if (ref !== undefined && ref !== null && typeof ref !== 'string') return 'A reference is text.'
  const v = typeof ref === 'string' ? ref.trim() : ''
  if (!v) return null
  if (new RegExp(`^env:${SECRET_ENV_PREFIX}[A-Za-z0-9_]{1,128}$`).test(v)) return null
  if (/^file:\S{1,500}$/.test(v)) return null
  return `Use env:${SECRET_ENV_PREFIX}<NAME> or file:<path inside CC_MCP_SECRETS_DIR>; a secret value is refused.`
}

export function headerError(h) {
  const v = typeof h === 'string' ? h.trim() : ''
  return !v || HEADER.test(v) ? null : 'A header name is 1-64 of A-Z a-z 0-9 -'
}

export function endpointError(url) {
  const v = typeof url === 'string' ? url.trim() : ''
  if (!v) return 'Required'
  if (!/^https:\/\/[^\s/]+/.test(v)) return 'An https:// URL'
  return null
}

export function ttlError(v) {
  if (v === '' || v === undefined || v === null) return null
  const n = Number(v)
  return Number.isInteger(n) && n >= 1 && n <= 3600 ? null : 'Whole seconds, 1-3600'
}

// The fixed sets of the "Credential" choice. One list each: the form's selects, the checks and the body all read these.
export const CREDENTIAL_MODES = [
  { value: 'static', label: 'Shared credential' },
  { value: 'exchange', label: 'Act as the caller' },
]
export const EXCHANGE_STYLES = [
  { value: 'entra_obo', label: 'Microsoft Entra (on-behalf-of)' },
  { value: 'rfc8693', label: 'Standard token exchange (RFC 8693)' },
]
const EXCHANGE_KEYS = ['exchange_style', 'token_endpoint', 'exchange_audience', 'exchange_client_id', 'exchange_secret_ref']

export const isExchange = values => !!values && values.credential_mode === 'exchange'

const text = v => (typeof v === 'string' ? v.trim() : '')

// The body of a create or an edit from the form values. `previous` (an edit) leaves out what did not change, so an
// edit never re-sends a reference it did not touch. "Act as the caller" never carries a static credential (it is
// cleared when a server flips to it); "Shared credential" never carries exchange settings, and a flip back to it
// sends allow_opaque_token false.
export function serverBody(values, previous) {
  const body = {}
  const put = (k, v) => {
    if (previous && (previous[k] ?? null) === v) return
    body[k] = v
  }
  if (!previous) body.asset_id = values.asset_id
  put('endpoint', String(values.endpoint || '').trim())
  const wasExchange = !!previous && previous.credential_mode === 'exchange'
  if (isExchange(values)) {
    if (!wasExchange) body.credential_mode = 'exchange'
    if (previous && previous.credential_ref != null) body.credential_ref = null
    if (previous && previous.credential_header != null) body.credential_header = null
    if (previous && !wasExchange) {
      for (const k of EXCHANGE_KEYS) body[k] = text(values[k])
      body.allow_opaque_token = values.allow_opaque_token === true
    } else {
      for (const k of EXCHANGE_KEYS) put(k, text(values[k]))
      put('allow_opaque_token', values.allow_opaque_token === true)
    }
  } else {
    if (wasExchange) {
      body.credential_mode = 'static'
      body.allow_opaque_token = false
    }
    const keep = wasExchange ? (k, v) => { body[k] = v } : put
    keep('credential_ref', String(values.credential_ref || '').trim() || null)
    keep('credential_header', String(values.credential_header || '').trim() || null)
  }
  if (values.probe_ttl_s !== '' && values.probe_ttl_s !== undefined && values.probe_ttl_s !== null) {
    put('probe_ttl_s', Number(values.probe_ttl_s))
  }
  return body
}

// The probe answer of a create, an edit or "probe again", in words.
export const PROBE_WORDS = {
  observed: 'Observed: review the tools and approve.',
  not_recorded: 'The server answered but the observation was not stored. Probe again.',
  upstream_unavailable: 'The server could not be reached or answered unusably. It stays pending.',
  upstream_credential_unavailable: 'The credential reference cannot be read on the host. It stays pending.',
  probe_skipped: 'Not probed: this server acts as the caller, and its gateway client id or its client secret reference is not set, so the gateway has no token of its own to probe with. Set both and probe again. (A failed token request shows as exchange_denied or exchange_unavailable instead.)',
  exchange_denied: 'The identity provider refused the gateway client\'s own token request. Check the client id, the secret reference and the audience. The usual cause is a missing application permission or admin consent on the upstream API (to confirm in your tenant). It stays pending.',
  exchange_unavailable: 'The identity provider (token endpoint) could not be reached or answered unusably. It stays pending; probe again shortly. If it persists, check for a missing application permission or admin consent on the upstream API (to confirm in your tenant).',
}

// What a caller or an admin sees when the gateway refuses a call to an "Act as the caller" server, in words.
export const REFUSAL_WORDS = {
  exchange_subject_missing: 'The call carried no user token. The calling app must send the signed-in user\'s access token in the X-CC-Subject-Token header next to its AgentQila credential.',
  exchange_subject_invalid: 'The user token in X-CC-Subject-Token was not accepted. Single sign-on (SSO) must be enabled with an issuer, and the token must be signed by that issuer, unexpired, and issued for this server\'s gateway client id. Its user (oid, else sub) must also be linked to the AgentQila user making the call, who must be active. Otherwise the call is refused, including when the token belongs to someone else.',
  exchange_denied: 'The identity provider refused to exchange the user token (consent missing, user not allowed, or the audience is wrong). Nothing was sent to the server.',
  exchange_unavailable: 'The identity provider could not be reached or answered unusably, so the call failed closed. The shared credential is never used instead.',
  exchange_view_mismatch: 'The tools this caller would see differ from the approved ones, so the call was refused. Review the server again.',
  server_quarantined: 'The server\'s definitions changed and it is quarantined until an admin approves them again.',
}

export function refusalText(code) {
  return typeof code === 'string' && Object.hasOwn(REFUSAL_WORDS, code) ? REFUSAL_WORDS[code] : ''
}

export function probeText(code) {
  if (typeof code !== 'string' || !code) return ''
  return Object.hasOwn(PROBE_WORDS, code) ? PROBE_WORDS[code] : 'The probe failed. It stays pending.'
}

export function probeOk(code) {
  return code === 'observed'
}

// The status words of a gateway server (a StatusBadge status and its text).
export const SERVER_STATUS = {
  pending: { status: 'pending', label: 'pending review' },
  approved: { status: 'approved', label: 'approved' },
  quarantined: { status: 'quarantined', label: 'quarantined: definitions changed' },
}

export function serverStatus(s) {
  const k = typeof s === 'string' ? s : (s && s.status)
  return Object.hasOwn(SERVER_STATUS, k) ? SERVER_STATUS[k] : { status: 'unknown', label: 'unknown' }
}

// Account list rows: the server fields plus its status words and where it lives; `assets` is the account tools list
// ({asset_id, kind, catalog, namespace}). Quarantined first, then pending, then approved.
export function serverRows(servers, assets) {
  const where = new Map((Array.isArray(assets) ? assets : []).map(a => [a.asset_id, [a.catalog, a.namespace].filter(Boolean).join(' › ')]))
  const rank = { quarantined: 0, pending: 1, approved: 2 }
  const rows = (Array.isArray(servers) ? servers : []).filter(s => s && typeof s === 'object').map(s => {
    const st = serverStatus(s)
    return { ...s, key: s.server_id, location: where.get(s.asset_id) || '', status_label: st.label, badge: st.status }
  })
  return rows.sort((a, b) => (rank[a.status] ?? 3) - (rank[b.status] ?? 3) || String(a.name).localeCompare(String(b.name)))
}

// The mcp_server assets without a gateway row yet, as select options.
export function assetOptions(assets, servers) {
  const used = new Set((Array.isArray(servers) ? servers : []).map(s => s.asset_id))
  return (Array.isArray(assets) ? assets : []).filter(a => a && a.kind === 'mcp_server' && !used.has(a.asset_id))
    .map(a => ({ value: a.asset_id, label: `${a.name}${a.catalog ? ` (${[a.catalog, a.namespace].filter(Boolean).join(' › ')})` : ''}` }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

function defs(snapshot) {
  return snapshot && Array.isArray(snapshot.tools) ? snapshot.tools.filter(t => t && typeof t.name === 'string') : []
}

// The review model from GET .../snapshot: every tool of the observation with how it differs from the approved
// snapshot (added | changed | same), the tools the observation dropped, and whether the instructions changed.
// `digest` is what the Approve button sends (exactly the newest observation's digest).
export function reviewModel(answer) {
  const a = answer && typeof answer === 'object' ? answer : {}
  const diff = a.diff && typeof a.diff === 'object' ? a.diff : {}
  const dt = diff.tools && typeof diff.tools === 'object' ? diff.tools : {}
  const added = new Set(dt.added || [])
  const changed = new Set(dt.changed || [])
  const before = new Map(defs(a.approved).map(t => [t.name, t]))
  const text = v => (typeof v === 'string' ? v : '')
  const tools = defs(a.observed).map(t => ({
    name: t.name, description: text(t.description),
    change: added.has(t.name) ? 'added' : changed.has(t.name) ? 'changed' : 'same',
    approved_description: before.has(t.name) ? text(before.get(t.name).description) : null,
  }))
  const removed = (dt.removed || []).map(name => ({ name, description: before.has(name) ? text(before.get(name).description) : '' }))
  const dp = diff.prompts && typeof diff.prompts === 'object' ? diff.prompts : {}
  const digest = typeof a.observed_digest === 'string' && DIGEST.test(a.observed_digest) ? a.observed_digest : null
  const approved = !!digest && a.status === 'approved' && a.approved_digest === digest
  return {
    tools, removed, digest, approved,
    prompts: { added: dp.added || [], removed: dp.removed || [], changed: dp.changed || [] },
    instructions_changed: diff.instructions_changed === true,
    instructions: a.observed ? text(a.observed.instructions) : '',
    canApprove: !!digest && !approved,
    first: !a.approved_digest,
  }
}

// One line on what approving the observation changes.
export function reviewSummary(model) {
  if (!model.digest) return 'No observation yet. Probe the server first.'
  const bits = []
  const count = c => model.tools.filter(t => t.change === c).length
  if (count('added')) bits.push(`${count('added')} tool${count('added') > 1 ? 's' : ''} added`)
  if (count('changed')) bits.push(`${count('changed')} tool${count('changed') > 1 ? 's' : ''} changed`)
  if (model.removed.length) bits.push(`${model.removed.length} removed`)
  const p = model.prompts
  if (p.added.length || p.removed.length || p.changed.length) bits.push('prompts changed')
  if (model.instructions_changed) bits.push('instructions changed')
  if (!bits.length) return model.approved ? 'This is the approved snapshot.' : 'No change from the approved snapshot.'
  return `${model.first ? 'First approval' : 'Changes since the approved snapshot'}: ${bits.join(', ')}.`
}

// ---- workspace page ----

// The gateway URL of a server: the proxy's public URL + the path the API answered (/mcp/<ws>/<name>); '' without a
// proxy URL or with a path outside /mcp/.
export function gatewayUrl(base, path) {
  const b = typeof base === 'string' ? base.trim().replace(/\/+$/, '') : ''
  const p = typeof path === 'string' && /^\/mcp\/ws_[A-Za-z0-9_]+\/[A-Za-z0-9_-]+$/.test(path) ? path : ''
  return b && p ? b + p : ''
}

// Client configuration for one server: Claude Code's command and a .mcp.json entry. The token is read from the
// environment (`${CC_TOKEN}`), so nothing here is a secret; a name that is not a plain server name gives none.
export function clientSnippets(name, url) {
  if (typeof name !== 'string' || !SERVER_NAME.test(name) || typeof url !== 'string' || !url) return []
  const header = 'Authorization: Bearer ${CC_TOKEN}'
  return [
    { id: 'claude-cli', label: 'Claude Code (command)',
      text: `claude mcp add --transport http ${name} ${url} --header "${header}"` },
    { id: 'mcp-json', label: '.mcp.json',
      text: `{"mcpServers": {${JSON.stringify(name)}: {"type": "http", "url": ${JSON.stringify(url)}, "headers": {"Authorization": "Bearer \${CC_TOKEN}"}}}}` },
  ]
}

// Workspace list rows: status words and the usable tool count, with the full URL when the proxy URL is known.
export function workspaceRows(answer, base) {
  const list = answer && Array.isArray(answer.servers) ? answer.servers : []
  return list.filter(s => s && typeof s === 'object').map(s => {
    const st = serverStatus(s)
    const n = Number.isInteger(s.tools_allowed) ? s.tools_allowed : 0
    return { ...s, key: s.server_id, badge: st.status, status_label: st.label, tools_allowed: n,
      full_url: gatewayUrl(base, s.url) }
  })
}
