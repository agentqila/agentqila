// A2A gateway pages (C3 R4): the pure parts behind Account › Agents › A2A gateway and the workspace Agents page.
// Nothing here decides access or approval: the server does (an org admin, or manage on the agent asset; a digest that
// is not the newest observation is 409 card_changed; whether a member may call an agent is cc-catalog's agent_decide).
// This only words the answers, checks the shape of a form before it is sent, and builds the client snippets, which
// carry `${CC_TOKEN}` and never a token.

export const SECRET_ENV_PREFIX = 'CC_A2A_SECRET_'
export const REF_HINT = `env:${SECRET_ENV_PREFIX}<NAME> (an environment variable on the proxy and dashboard hosts) or file:<path inside CC_A2A_SECRETS_DIR>. Never the secret itself.`
export const CARD_PATH = '/.well-known/agent-card.json'
const HEADER = /^[A-Za-z0-9-]{1,64}$/
const DIGEST = /^[0-9a-f]{64}$/
const AGENT_NAME = /^[A-Za-z0-9_.-]{1,64}$/

// A credential reference (never a value) in the shape the server accepts; '' is allowed (an agent with no auth).
export function refError(ref) {
  if (ref !== undefined && ref !== null && typeof ref !== 'string') return 'A reference is text.'
  const v = typeof ref === 'string' ? ref.trim() : ''
  if (!v) return null
  if (new RegExp(`^env:${SECRET_ENV_PREFIX}[A-Za-z0-9_]{1,128}$`).test(v)) return null
  if (/^file:\S{1,500}$/.test(v)) return null
  return `Use env:${SECRET_ENV_PREFIX}<NAME> or file:<path inside CC_A2A_SECRETS_DIR>; a secret value is refused.`
}

export function headerError(h) {
  const v = typeof h === 'string' ? h.trim() : ''
  return !v || HEADER.test(v) ? null : 'A header name is 1-64 of A-Z a-z 0-9 -'
}

export function cardUrlError(url) {
  const v = typeof url === 'string' ? url.trim() : ''
  if (!v) return 'Required'
  if (!/^https:\/\/[^\s/@]+\//.test(v)) return 'An https:// URL'
  if (!v.endsWith(CARD_PATH)) return `The card URL ends with ${CARD_PATH}`
  return null
}

// A whole number in [lo, hi]; '' (keep the default) passes.
export function intError(v, lo, hi) {
  if (v === '' || v === undefined || v === null) return null
  const n = Number(v)
  return Number.isInteger(n) && n >= lo && n <= hi ? null : `Whole number, ${lo}-${hi}`
}

// The form's numeric settings: [field, lo, hi] (a2a_store's bounds).
export const NUMBERS = [['probe_ttl_s', 15, 3600], ['max_depth', 1, 7], ['caller_rpm', 1, 100000],
  ['caller_open_tasks', 1, 1000]]
export const FORWARD_IDENTITY = ['none', 'cc_jwt']
export const SUBJECTS = ['pairwise', 'principal_id']

// The body of a create or an edit from the form values. `previous` (an edit) leaves out what did not change, so an
// edit never re-sends a reference it did not touch (and never resets the agent by accident).
export function agentBody(values, previous) {
  const v = values || {}
  const body = {}
  const put = (k, val) => {
    if (previous && JSON.stringify(previous[k] ?? null) === JSON.stringify(val)) return
    body[k] = val
  }
  if (!previous) body.asset_id = v.asset_id
  put('card_url', String(v.card_url || '').trim())
  put('credential_ref', String(v.credential_ref || '').trim() || null)
  put('credential_header', String(v.credential_header || '').trim() || null)
  for (const [k] of NUMBERS) {
    if (v[k] !== '' && v[k] !== undefined && v[k] !== null) put(k, Number(v[k]))
  }
  for (const k of ['delegation', 'allow_binary_parts']) {
    if (v[k] !== undefined) put(k, v[k] === true || v[k] === 'true')
  }
  if (FORWARD_IDENTITY.includes(v.forward_identity)) put('forward_identity', v.forward_identity)
  if (SUBJECTS.includes(v.subject)) put('subject', v.subject)
  return body
}

// The probe answer of a create, an edit or "probe again", in words.
export const PROBE_WORDS = {
  observed: 'Observed: review the card and approve.',
  not_recorded: 'The agent answered but the observation was not stored. Probe again.',
  agent_unavailable: 'The agent could not be reached or its card is not usable (A2A 1.0, JSON-RPC). It stays pending.',
  upstream_credential_unavailable: 'The credential reference cannot be read on the host. It stays pending.',
}

export function probeText(code) {
  if (typeof code !== 'string' || !code) return ''
  return Object.hasOwn(PROBE_WORDS, code) ? PROBE_WORDS[code] : 'The probe failed. It stays pending.'
}

export function probeOk(code) {
  return code === 'observed'
}

// The status words of a gateway agent (a StatusBadge status and its text).
export const AGENT_STATUS = {
  pending: { status: 'pending', label: 'pending review' },
  approved: { status: 'approved', label: 'approved' },
  quarantined: { status: 'quarantined', label: 'quarantined: card changed' },
  disabled: { status: 'disabled', label: 'disabled' },
}

export function agentStatus(s) {
  const k = typeof s === 'string' ? s : (s && s.status)
  return Object.hasOwn(AGENT_STATUS, k) ? AGENT_STATUS[k] : { status: 'unknown', label: 'unknown' }
}

// The caller state of an agent (AG5) in words.
export function callerText(caller) {
  const c = caller && typeof caller === 'object' ? caller : {}
  if (c.enabled !== true) return 'not a caller'
  const n = Number.isInteger(c.credentials) ? c.credentials : 0
  return `caller · ${n} credential${n === 1 ? '' : 's'}`
}

// Account list rows: the agent fields plus status words, the caller words and where the asset lives (`assets` from
// the same answer: {asset_id, catalog, namespace}). Quarantined first, then pending, approved, disabled.
export function agentRows(agents, assets) {
  const where = new Map((Array.isArray(assets) ? assets : []).map(a => [a.asset_id, [a.catalog, a.namespace].filter(Boolean).join(' › ')]))
  const rank = { quarantined: 0, pending: 1, approved: 2, disabled: 3 }
  const rows = (Array.isArray(agents) ? agents : []).filter(a => a && typeof a === 'object').map(a => {
    const st = agentStatus(a)
    return { ...a, key: a.agent_id, location: where.get(a.asset_id) || '', status_label: st.label, badge: st.status,
      caller_label: callerText(a.caller) }
  })
  return rows.sort((a, b) => (rank[a.status] ?? 4) - (rank[b.status] ?? 4) || String(a.name).localeCompare(String(b.name)))
}

// The agent assets without a gateway row yet, as select options.
export function assetOptions(assets) {
  return (Array.isArray(assets) ? assets : []).filter(a => a && a.registered !== true && AGENT_NAME.test(String(a.name)))
    .map(a => ({ value: a.asset_id, label: `${a.name}${a.catalog ? ` (${[a.catalog, a.namespace].filter(Boolean).join(' › ')})` : ''}` }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

// The workspaces an agent may be enabled as a caller in (those binding its asset's catalog).
export function callerWorkspaces(assets, assetId) {
  const a = (Array.isArray(assets) ? assets : []).find(x => x && x.asset_id === assetId)
  return a && Array.isArray(a.workspaces) ? a.workspaces.filter(w => w && w.id).map(w => ({ value: w.id, label: w.name || w.id })) : []
}

function skillsOf(card) {
  return card && Array.isArray(card.skills) ? card.skills.filter(s => s && typeof s.id === 'string') : []
}

function keyed(d) {
  const x = d && typeof d === 'object' ? d : {}
  return { added: x.added || [], removed: x.removed || [], changed: x.changed || [] }
}

// What else the diff says changed (cc-a2a card_diff), in words, in a fixed order.
const FLAGS = [
  ['endpoint_changed', 'endpoint moved'], ['interfaces_changed', 'interfaces'], ['security_requirements_changed', 'security requirements'],
  ['capabilities_changed', 'capabilities'], ['provider_changed', 'provider'], ['name_changed', 'name'],
  ['description_changed', 'description'], ['version_changed', 'version'], ['modes_changed', 'input / output modes'],
  ['extended_changed', 'extended card'], ['other_changed', 'other fields'],
]

// The review model from GET .../card: every skill of the observed card with how it differs from the approved one
// (added | changed | same), the skills it dropped, the schemes and extensions diffs, the other changed parts, and
// the full card for the reviewer. `digest` is what the Approve button sends (exactly the newest observation's).
export function reviewModel(answer) {
  const a = answer && typeof answer === 'object' ? answer : {}
  const diff = a.diff && typeof a.diff === 'object' ? a.diff : {}
  const ds = keyed(diff.skills)
  const added = new Set(ds.added)
  const changed = new Set(ds.changed)
  const before = new Map(skillsOf(a.approved).map(s => [s.id, s]))
  const text = v => (typeof v === 'string' ? v : '')
  const skills = skillsOf(a.observed).map(s => ({
    id: s.id, name: text(s.name), description: text(s.description),
    change: added.has(s.id) ? 'added' : changed.has(s.id) ? 'changed' : 'same',
    approved_description: before.has(s.id) ? text(before.get(s.id).description) : null,
  }))
  const removed = ds.removed.map(id => ({ id, name: before.has(id) ? text(before.get(id).name) : '' }))
  const digest = typeof a.observed_digest === 'string' && DIGEST.test(a.observed_digest) ? a.observed_digest : null
  const approved = !!digest && a.status === 'approved' && a.approved_digest === digest
  const first = !a.approved_digest
  return {
    skills, removed, digest, approved, first,
    extended_skills: keyed(diff.extended_skills),
    security_schemes: keyed(diff.security_schemes),
    extensions: keyed(diff.extensions),
    flags: first ? [] : FLAGS.filter(([k]) => diff[k] === true).map(([, words]) => words),
    signed: a.signed === true,
    card: a.observed && typeof a.observed === 'object' ? JSON.stringify(a.observed, null, 2) : '',
    canApprove: !!digest && !approved && a.status !== 'disabled',
  }
}

// One line on what approving the observation changes.
export function reviewSummary(model) {
  if (!model.digest) return 'No observation yet. Probe the agent first.'
  const bits = []
  const count = c => model.skills.filter(s => s.change === c).length
  const plural = (n, w) => `${n} ${w}${n > 1 ? 's' : ''}`
  if (count('added')) bits.push(`${plural(count('added'), 'skill')} added`)
  if (count('changed')) bits.push(`${plural(count('changed'), 'skill')} changed`)
  if (model.removed.length) bits.push(`${model.removed.length} removed`)
  const es = model.extended_skills
  if (!model.first && es.added.length + es.removed.length + es.changed.length) bits.push('extended skills changed')
  const sec = model.security_schemes
  if (!model.first && sec.added.length + sec.removed.length + sec.changed.length) bits.push('security schemes changed')
  const ext = model.extensions
  if (!model.first && ext.added.length + ext.removed.length + ext.changed.length) bits.push('extensions changed')
  bits.push(...model.flags)
  if (!bits.length) return model.approved ? 'This is the approved card.' : 'No change from the approved card.'
  return `${model.first ? 'First approval' : 'Changes since the approved card'}: ${bits.join(', ')}.`
}

// ---- workspace page ----

// A gateway URL: the proxy's public URL + the path the API answered (/a2a/<ws>/<name>, optionally the card path);
// '' without a proxy URL or with a path outside /a2a/.
export function gatewayUrl(base, path) {
  const b = typeof base === 'string' ? base.trim().replace(/\/+$/, '') : ''
  const re = /^\/a2a\/ws_[A-Za-z0-9_]+\/[A-Za-z0-9_.-]{1,64}(\/\.well-known\/agent-card\.json)?$/
  const p = typeof path === 'string' && re.test(path) ? path : ''
  return b && p ? b + p : ''
}

// Client snippets for one agent: read the republished card, and send a message (A2A 1.0 JSON-RPC). The token is read
// from the environment (`${CC_TOKEN}`), so nothing here is a secret; a name that is not a plain agent name gives none.
export function clientSnippets(name, url, cardUrl) {
  if (typeof name !== 'string' || !AGENT_NAME.test(name) || typeof url !== 'string' || !url) return []
  const auth = '-H "Authorization: Bearer ${CC_TOKEN}"'
  const send = JSON.stringify({ jsonrpc: '2.0', id: '1', method: 'SendMessage', params: { message: {
    role: 'ROLE_USER', messageId: 'm1', parts: [{ text: 'Hello' }] } } })
  const out = []
  if (typeof cardUrl === 'string' && cardUrl) {
    out.push({ id: 'card', label: 'Agent card (curl)', text: `curl -s ${auth} -H "A2A-Version: 1.0" ${cardUrl}` })
  }
  out.push({ id: 'send', label: 'Send a message (curl)',
    text: `curl -s ${auth} -H "A2A-Version: 1.0" -H "Content-Type: application/json" \\\n  -d '${send}' \\\n  ${url}` })
  out.push({ id: 'env', label: 'Any A2A 1.0 client', text: `A2A_AGENT_URL=${url}\nA2A_HEADERS="Authorization: Bearer \${CC_TOKEN}; A2A-Version: 1.0"` })
  return out
}

// The words for why a member may not call an agent (agent_decide's reasons).
export const CALL_REASONS = {
  no_grant: 'no grant (read needed)',
  not_bound: 'catalog not bound to the workspace',
  unknown_scope: 'schema not in the catalog',
  agent_pending: 'card not approved yet',
  agent_quarantined: 'quarantined: card changed',
  agent_disabled: 'disabled',
  depth_exceeded: 'delegation too deep',
  delegation_cycle: 'delegation cycle',
  invalid_chain: 'invalid delegation chain',
}

export function callText(row) {
  if (row && row.may_call === true) return 'you may call it'
  const r = row && typeof row.reason === 'string' ? row.reason : ''
  return `not callable — ${Object.hasOwn(CALL_REASONS, r) ? CALL_REASONS[r] : (r || 'unknown reason')}`
}

// Workspace list rows: status words, the call verdict, and the full URLs when the proxy URL is known.
export function workspaceRows(answer, base) {
  const list = answer && Array.isArray(answer.agents) ? answer.agents : []
  return list.filter(a => a && typeof a === 'object').map(a => {
    const st = agentStatus(a)
    const location = [a.catalog_name, a.namespace_name].filter(x => typeof x === 'string' && x).join(' › ')
    return { ...a, key: a.agent_id, location, badge: st.status, status_label: st.label, may_call: a.may_call === true,
      call_label: callText(a), full_url: gatewayUrl(base, a.url), full_card_url: gatewayUrl(base, a.card_path) }
  })
}
