// Pure helpers of Account › Gateways and Cost › Reconciliation (C3 R3 Portkey / LiteLLM). Nothing here decides access,
// identity or a verdict: the server does (the store validates every field, cc_rules::reconcile gives the verdict).
// This only words the choices, checks the shape of a form before it is sent, and shapes the reconciliation answers.
import { money } from './cost.js'

export const SECRET_ENV_PREFIX = 'CC_GW_SECRET_'
export const REF_HELP = `env:${SECRET_ENV_PREFIX}<NAME> (an environment variable on the dashboard and proxy hosts) or `
  + 'file:<path inside CC_GATEWAY_SECRETS_DIR>. The secret itself is never entered here.'
export const MAX_CIDRS = 32
export const KEY_MAX_DAYS = 90
export const KEY_LIMIT = 2

export const KINDS = [{ value: 'litellm', label: 'LiteLLM' }, { value: 'portkey', label: 'Portkey' }]

export const OUTBOUND_MODES = [
  { value: 'managed', label: 'Managed', line: 'AQ sends the gateway key a reference names (per workspace, else the default); clients never hold it.' },
  { value: 'client', label: 'Client', line: 'Clients send their own gateway key, and their AQ token in X-CC-Token; AQ holds no gateway key.' },
]

export const INBOUND_MODES = [
  { value: 'gateway_only', label: 'Gateway only', line: 'Every request is attributed to the gateway service principal, not to the person behind it.' },
  { value: 'user_token', label: 'User token', line: 'The gateway forwards the caller\'s own AQ token (X-CC-User-Token); requests are attributed to that person.' },
  { value: 'asserted', label: 'Asserted (LiteLLM only)', line: 'The gateway signs the caller\'s identity per request with a shared secret; AQ trusts the signature.' },
]

export const RELAY_WARNING = 'This gateway is both in front of AQ and behind it, so a request travels AQ, the gateway, AQ. '
  + 'Without a hop key AQ counts such a relay twice. Use a separate gateway for each direction, or mark the hop.'

export const CLASS_LABELS = {
  gateway_cache_hit: 'Gateway cache hit', unpriced: 'Unpriced', model_mismatch: 'Model differs',
  token_mismatch: 'Tokens differ', price_mismatch: 'Price differs', outside_cc: 'Outside AQ',
}
export const CLASS_HELP = {
  gateway_cache_hit: 'The gateway answered from its cache; left out of the totals.',
  unpriced: 'AQ cannot price the model, or the gateway row has no USD cost; left out of the totals.',
  model_mismatch: 'AQ and the gateway recorded different model families.',
  token_mismatch: 'Same request, different token counts.',
  price_mismatch: 'Same model and tokens, different price.',
  outside_cc: 'Gateway rows made with a key that is not AQ\'s: traffic that never went through AQ. Not a failure and not in the totals.',
}
const COUNTED = ['gateway_cache_hit', 'unpriced', 'model_mismatch', 'token_mismatch', 'price_mismatch']

export function kindLabel(kind) {
  const k = KINDS.find(x => x.value === kind)
  return k ? k.label : String(kind || '—')
}

export function modeLine(modes, value) {
  const m = modes.find(x => x.value === value)
  return m ? m.line : ''
}

// ---- form checks ----

// A credential reference (never a value); '' is allowed (no credential).
export function refProblem(ref) {
  const v = typeof ref === 'string' ? ref.trim() : ''
  if (!v) return ''
  if (new RegExp(`^env:${SECRET_ENV_PREFIX}[A-Za-z0-9_]{1,128}$`).test(v)) return ''
  if (/^file:\S{1,500}$/.test(v)) return ''
  return `Use env:${SECRET_ENV_PREFIX}<NAME> or file:<path>; a secret value is refused.`
}

export function urlProblem(url, required = true) {
  const v = typeof url === 'string' ? url.trim() : ''
  if (!v) return required ? 'Required' : ''
  return /^https?:\/\/[^\s/]+/.test(v) ? '' : 'An https:// URL'
}

export function headerProblem(h) {
  const v = typeof h === 'string' ? h.trim() : ''
  return !v || /^[A-Za-z0-9-]{1,64}$/.test(v) ? '' : 'A header name is 1-64 of A-Z a-z 0-9 -'
}

// "10.0.0.0/8, 2001:db8::/32" or one per line -> an array of trimmed entries.
export function parseCidrs(text) {
  return String(text || '').split(/[\s,]+/).map(s => s.trim()).filter(Boolean)
}

function addressOk(c) {
  if (c.includes(':')) return /^[0-9A-Fa-f:.]+(\/\d{1,3})?$/.test(c) && c.split('/')[0].includes(':')
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:\/(\d{1,2}))?$/.exec(c)
  return !!m && m.slice(1, 5).every(n => Number(n) <= 255) && (m[5] === undefined || Number(m[5]) <= 32)
}

export function cidrProblem(list) {
  if (list.length > MAX_CIDRS) return `At most ${MAX_CIDRS} addresses`
  const bad = list.find(c => !addressOk(c))
  return bad ? `Not an address or CIDR: ${bad.slice(0, 40)}` : ''
}

export function keyDaysProblem(v) {
  if (v === '' || v === undefined || v === null) return ''
  const n = Number(v)
  return Number.isInteger(n) && n >= 1 && n <= KEY_MAX_DAYS ? '' : `Whole days, 1-${KEY_MAX_DAYS}`
}

// One message for the first problem of a form (a gateway); '' when it can be sent.
export function formProblem(v) {
  if (!String(v.name || '').trim()) return 'A name is required'
  if (!v.kind) return 'Choose the kind'
  const base = urlProblem(v.base_url)
  if (base) return `Base URL: ${base}`
  const admin = urlProblem(v.admin_url, false)
  if (admin) return `Admin URL: ${admin}`
  for (const [k, label] of [['log_credential_ref', 'Log credential'], ['default_key_ref', 'Default key'],
    ['default_virtual_key_ref', 'Default virtual key'], ['assertion_secret_ref', 'Assertion secret']]) {
    const p = refProblem(v[k])
    if (p) return `${label}: ${p}`
  }
  const header = headerProblem(v.litellm_key_header_name)
  if (header) return `Key header: ${header}`
  const cidr = cidrProblem(parseCidrs(v.source_cidrs))
  if (cidr) return `Source addresses: ${cidr}`
  if (!v.outbound && !v.inbound) return 'Turn on at least one direction'
  if (v.inbound && !v.principal_id) return 'An inbound gateway needs a service principal'
  if (v.inbound && v.kind === 'portkey' && v.inbound_identity === 'asserted') {
    return 'Portkey cannot sign an assertion; choose gateway only or user token'
  }
  if (v.inbound && v.inbound_identity === 'asserted' && !String(v.assertion_secret_ref || '').trim()) {
    return 'Asserted identity needs an assertion secret reference'
  }
  return ''
}

const STRINGS = ['name', 'kind', 'base_url', 'admin_url', 'log_credential_ref', 'default_key_ref', 'default_virtual_key_ref',
  'portkey_config_id', 'litellm_key_header_name', 'principal_id', 'assertion_secret_ref']
const OPTIONAL = new Set(['admin_url', 'log_credential_ref', 'default_key_ref', 'default_virtual_key_ref', 'portkey_config_id',
  'litellm_key_header_name', 'principal_id', 'assertion_secret_ref'])

export function emptyForm() {
  return { name: '', kind: 'litellm', base_url: '', admin_url: '', log_credential_ref: '', outbound: true,
    outbound_credentials: 'managed', default_key_ref: '', default_virtual_key_ref: '', portkey_config_id: '',
    litellm_key_header_name: '', inbound: false, inbound_identity: 'gateway_only', principal_id: '',
    assertion_secret_ref: '', source_cidrs: '' }
}

export function formFromGateway(g) {
  const f = emptyForm()
  for (const k of STRINGS) f[k] = g[k] == null ? '' : String(g[k])
  for (const k of ['outbound', 'inbound']) f[k] = !!g[k]
  f.outbound_credentials = g.outbound_credentials || 'managed'
  f.inbound_identity = g.inbound_identity || 'gateway_only'
  f.source_cidrs = (g.source_cidrs || []).join('\n')
  return f
}

function field(k, v) {
  if (STRINGS.includes(k)) {
    const s = String(v ?? '').trim()
    return OPTIONAL.has(k) && s === '' ? null : s
  }
  if (k === 'source_cidrs') return parseCidrs(v)
  return v
}

// Fields that only apply to one kind never go to the other (the server refuses them).
function applies(k, kind) {
  if (k === 'portkey_config_id' || k === 'default_virtual_key_ref') return kind === 'portkey'
  if (k === 'litellm_key_header_name') return kind === 'litellm'
  return true
}

export function createBody(v) {
  const body = {}
  for (const k of Object.keys(emptyForm())) {
    if (!applies(k, v.kind)) continue
    const x = field(k, v[k])
    if (x === null || (Array.isArray(x) && !x.length)) continue
    body[k] = x
  }
  return body
}

// What changed in an edit (the server checks and withdraws only what the request sets); {} when nothing did.
export function editPatch(g, v) {
  const before = formFromGateway(g)
  const patch = {}
  for (const k of Object.keys(emptyForm())) {
    if (k === 'kind' || !applies(k, g.kind)) continue  // a gateway's kind is fixed
    if (JSON.stringify(field(k, before[k])) !== JSON.stringify(field(k, v[k]))) patch[k] = field(k, v[k])
  }
  return patch
}

// ---- list rows ----

export function directionText(g) {
  const d = [g.outbound ? 'Outbound' : null, g.inbound ? 'Inbound' : null].filter(Boolean)
  return d.length ? d.join(' + ') : 'Off'
}

export function liveKeys(g) {
  return ((g && g.keys) || []).filter(k => k.status === 'active')
}

// A key's StatusBadge status: active | expired | revoked (anything else reads as unknown).
export function keyTone(k) {
  return k && ['active', 'expired', 'revoked'].includes(k.status) ? k.status : 'unknown'
}

export function issueBlocked(g) {
  if (!g.inbound) return 'Turn on inbound first: keys are for the gateway calling AQ.'
  if (liveKeys(g).length >= KEY_LIMIT) return `At most ${KEY_LIMIT} live keys per gateway; revoke one to rotate.`
  return ''
}

export function relays(g) {
  return !!(g && g.outbound && g.inbound)
}

// A rotation: issue the new key first, switch the gateway to it, then revoke the old one.
export const ROTATION_STEPS = [
  'Issue a second key (at most two are live at once) and copy it: it is shown only once.',
  'Set it in the gateway\'s environment (CC_GATEWAY_KEY) and restart or reload the gateway.',
  'Revoke the old key here once the gateway uses the new one. A revoked key stops working on every proxy within seconds.',
]

export function issuedNotice(out) {
  return out && out.token ? { token: out.token, prefix: out.prefix, tokenId: out.token_id, expiresAt: out.expires_at } : null
}

// The snippet list for display: [{key, title, format, text, placeholders}].
export function snippetItems(answer) {
  const list = answer && Array.isArray(answer.snippets) ? answer.snippets : []
  return list.map((s, i) => ({
    key: `${s.direction}-${s.target}-${i}`,
    title: s.direction === 'outbound' ? 'AQ in front of the gateway (proxy environment)'
      : `The gateway behind AQ (${s.target === 'portkey' ? 'Portkey config' : 'LiteLLM config'})`,
    format: s.format, text: String(s.text || ''), placeholders: Array.isArray(s.placeholders) ? s.placeholders : [],
  }))
}

// ---- reconciliation ----

function num(v) {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null
  if (typeof v === 'string' && v.trim() !== '') {
    const n = Number(v)
    return Number.isFinite(n) ? n : null
  }
  return null
}

// {status, label} of a run for StatusBadge: ok | drift | unknown (with the pull error code when there is one).
export function verdictBadge(run) {
  const v = run && run.verdict
  if (v === 'ok') return { status: 'ok', label: 'OK' }
  if (v === 'drift') return { status: 'drift', label: 'Drift' }
  return { status: 'unknown', label: run && run.error ? `Unknown (${run.error})` : 'Unknown' }
}

export function diffText(pct) {
  const n = num(pct)
  if (n === null) return '—'
  const s = (Math.round(n * 100) / 100).toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 2 })
  return `${n > 0 ? '+' : ''}${s}%`
}

function when(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

export function windowText(run) {
  if (!run) return '—'
  const end = when(run.window_end)
  const start = when(run.window_start)
  return `${start} → ${start.slice(0, 10) === end.slice(0, 10) ? end.slice(11) : end}`
}

// Counted failure classes of a run, those with a count first; `outside_cc` is apart (it is not a failure).
export function classCounts(run) {
  const c = (run && run.classes && typeof run.classes === 'object') ? run.classes : {}
  return COUNTED.map(k => ({ cls: k, label: CLASS_LABELS[k], count: num(c[k]) ?? 0 }))
    .sort((a, b) => (b.count > 0) - (a.count > 0))
}

// One table row for a run: dollars (AQ vs gateway), the diff, the match counts, the verdict.
export function runRow(run, gw) {
  const t = (run && run.totals && typeof run.totals === 'object') ? run.totals : {}
  return {
    key: `${gw ? gw.gateway_id : ''}-${run.run_id}`, runId: run.run_id, gatewayId: gw && gw.gateway_id,
    gateway: gw && gw.name, direction: run.direction, window: windowText(run), windowEnd: run.window_end,
    ccUsd: num(t.cc_micros) === null ? '—' : money(t.cc_micros, 'micros'),
    gwUsd: num(t.gw_micros) === null ? '—' : money(t.gw_micros, 'micros'),
    diff: diffText(t.diff_pct), diffPct: num(t.diff_pct),
    matched: num(t.matched) ?? 0, unmatchedCc: num(t.unmatched_cc) ?? 0, unmatchedGw: num(t.unmatched_gw) ?? 0,
    outsideCc: num(t.outside_cc) ?? 0, badge: verdictBadge(run), error: run.error || null, classes: classCounts(run),
  }
}

// The newest run of each direction (runs come newest window first; the order is not trusted).
export function latestByDirection(runs) {
  const out = { outbound: null, inbound: null }
  for (const r of runs || []) {
    if (!r || !Object.hasOwn(out, r.direction)) continue
    const cur = out[r.direction]
    if (!cur || String(r.window_end) > String(cur.window_end)) out[r.direction] = r
  }
  return out
}

// [{direction, run|null}] for the directions a gateway has on, and any it still has runs for.
export function directionCards(gw) {
  const latest = latestByDirection(gw && gw.runs)
  return ['outbound', 'inbound'].filter(d => (gw && gw[d]) || latest[d]).map(d => ({ direction: d, run: latest[d] }))
}

export function truncatedNote(gw) {
  return gw && gw.truncated ? 'The window holds more runs than are listed; the newest are shown. Choose a shorter window.' : ''
}

// Discrepancies of a gateway's runs, flattened, largest difference first, tagged with their window.
export function discrepancyRows(runs) {
  const out = []
  for (const r of runs || []) {
    for (const d of Array.isArray(r.discrepancies) ? r.discrepancies : []) {
      const cc = num(d.cc_micros)
      const gw = num(d.gw_micros)
      out.push({
        key: `${r.run_id}-${d.gw_id}`, direction: r.direction, window: windowText(r), class: d.class,
        label: CLASS_LABELS[d.class] || String(d.class || '—'), requestId: d.cc_request_id || '—', gwId: d.gw_id || '—',
        ccUsd: cc === null ? '—' : money(cc, 'micros'), gwUsd: gw === null ? '—' : money(gw, 'micros'),
        absDiff: cc === null || gw === null ? -1 : Math.abs(cc - gw),
      })
    }
  }
  return out.sort((a, b) => b.absDiff - a.absDiff)
}

// ---- on-demand reconcile ----

export function jobFinished(job) {
  return !!job && job.status !== 'running'
}

export function jobText(job) {
  if (!job) return ''
  if (job.status === 'running') return 'Reconciling now… this can take a minute.'
  if (job.status === 'busy') return 'Another reconciliation holds the lock on this install; try again in a minute.'
  if (job.status === 'failed') return `Reconciliation failed${job.error ? ` (${job.error})` : ''}.`
  const runs = Array.isArray(job.runs) ? job.runs : []
  if (!runs.length) return 'Nothing to reconcile yet: no window was due.'
  return runs.map(r => `${r.direction}: ${r.verdict}${r.error ? ` (${r.error})` : ''}`).join('; ')
}

export function reconcileError(e) {
  if (e && e.status === 409) {
    return e.message === 'gateway_not_reconciled' ? 'Turn on a direction first.' : 'A reconciliation is already running for this gateway.'
  }
  if (e && e.status === 503) return 'Reconciliation is not available on this server.'
  return (e && e.message) || 'failed'
}
