// Pure helpers of Account › Workspaces › Runtime and the embedded SDK snippets (C3 R3 embedded SDK). Nothing here decides
// access or placement: the server does (runtime_store validates every field; the control plane signs the bundle). This
// words the choices, checks a form before it is sent, and shapes the hosts list and the snippets.
import { containsProviderKey } from './snippets.js'
import { money } from './cost.js'

// Server limits (runtime_store.TTL_RANGE, MAX_LEASE_MICROS, DEFAULTS); the API answers them too, as `limits`.
export const TTL_RANGE = [30, 300]
export const MAX_LEASE_USD = 10_000_000
export const DEFAULT_TTL_S = 120
export const DEFAULT_MAX_LEASE_USD = 2

export const PLACEMENTS = [
  { value: 'proxy_only', label: 'Proxy only',
    line: 'Apps cannot run the SDK in-process for this workspace: embedded calls are refused (embedded_not_permitted) and the proxy is the only path.' },
  { value: 'proxy_or_embedded', label: 'Proxy or embedded',
    line: 'Apps may also run the SDK in-process. The app holds the provider key, so it can bypass the SDK; use the proxy to enforce against the app\'s owner.' },
]

export const TAMPER_NOTE = 'An embedded app holds its own provider key and runs the checks in its own process. '
  + 'It is governed for honest use and audited, but code in that process can skip the SDK. Where the app\'s owner must be held to the rules, route it through the proxy.'

export const HOST_LIMIT = 200

export function placementLine(value) {
  const p = PLACEMENTS.find(x => x.value === value)
  return p ? p.line : ''
}

export function placementLabel(value) {
  const p = PLACEMENTS.find(x => x.value === value)
  return p ? p.label : String(value || '—')
}

// Seconds of a bundle's life -> "2 min", "90 s".
export function ttlText(seconds) {
  const s = Number(seconds)
  if (!Number.isFinite(s)) return '—'
  return s >= 60 && s % 60 === 0 ? `${s / 60} min` : `${s} s`
}

export const microsToUsd = micros => (Number.isFinite(Number(micros)) ? Number(micros) / 1_000_000 : null)

// The form's starting values from a runtime answer ({placement, bundle_ttl_s, max_lease_micros}).
export function formFromRuntime(rt) {
  const r = rt || {}
  const usd = microsToUsd(r.max_lease_micros)
  return {
    placement: r.placement || 'proxy_only',
    bundle_ttl_s: String(r.bundle_ttl_s ?? DEFAULT_TTL_S),
    max_lease_usd: String(usd === null ? DEFAULT_MAX_LEASE_USD : usd),
  }
}

export function ttlProblem(v) {
  const t = String(v ?? '').trim()
  if (!/^\d+$/.test(t)) return `A whole number of seconds, ${TTL_RANGE[0]} to ${TTL_RANGE[1]}.`
  const n = Number(t)
  return n >= TTL_RANGE[0] && n <= TTL_RANGE[1] ? '' : `Between ${TTL_RANGE[0]} and ${TTL_RANGE[1]} seconds.`
}

export function leaseProblem(v) {
  const t = String(v ?? '').trim()
  if (!/^\d+(\.\d{1,6})?$/.test(t)) return 'An amount in dollars, at most six decimals.'
  const n = Number(t)
  return n >= 0.000001 && n <= MAX_LEASE_USD ? '' : `Between $0.000001 and $${MAX_LEASE_USD.toLocaleString('en-US')}.`
}

export function formProblem(v) {
  return ttlProblem(v.bundle_ttl_s) || leaseProblem(v.max_lease_usd) || ''
}

// Dollars -> whole micro-dollars without float drift ("0.1" -> 100000).
export function usdToMicros(v) {
  const [whole, frac = ''] = String(v).trim().split('.')
  return Number(whole) * 1_000_000 + Number((frac + '000000').slice(0, 6))
}

// Only what changed, in the API's fields; {} when nothing did.
export function runtimePatch(current, form) {
  const cur = current || {}
  const out = {}
  if (form.placement !== (cur.placement || 'proxy_only')) out.placement = form.placement
  const ttl = Number(form.bundle_ttl_s)
  if (ttl !== Number(cur.bundle_ttl_s ?? DEFAULT_TTL_S)) out.bundle_ttl_s = ttl
  const micros = usdToMicros(form.max_lease_usd)
  if (micros !== Number(cur.max_lease_micros ?? DEFAULT_MAX_LEASE_USD * 1_000_000)) out.max_lease_micros = micros
  return out
}

// What a change tells the admin. A placement flip reaches hosts at their next epoch poll (the 15 s bound).
export function changeNotice(patch) {
  if (!patch || !Object.keys(patch).length) return ''
  if (patch.placement === 'proxy_only') return 'Embedded apps in this workspace are refused within about 15 seconds while the control plane is reachable.'
  if (patch.placement === 'proxy_or_embedded') return 'Embedded apps can now fetch a signed policy bundle for this workspace.'
  return 'Hosts pick up the new settings at their next policy check (about 15 seconds).'
}

export const HOST_ACTIVE_S = 300
export const HOST_IDLE_S = 86_400

// 'active' (seen in the last 5 min), 'idle' (last 24 h), 'inactive'.
export function hostState(host, nowMs = Date.now()) {
  const t = Date.parse(host && host.last_seen)
  if (!Number.isFinite(t)) return 'inactive'
  const age = (nowMs - t) / 1000
  return age <= HOST_ACTIVE_S ? 'active' : age <= HOST_IDLE_S ? 'idle' : 'inactive'
}

export function agoText(iso, nowMs = Date.now()) {
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return '—'
  const s = Math.max(0, Math.round((nowMs - t) / 1000))
  if (s < 60) return `${s} s ago`
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86_400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86_400)} d ago`
}

// Rows for the hosts table. The host id is the process's random id (shown short); nothing here is a secret.
export function hostRows(hosts, nowMs = Date.now()) {
  return (Array.isArray(hosts) ? hosts : []).slice(0, HOST_LIMIT).map(h => ({
    ...h,
    id: h.host_id,
    short: String(h.host_id || '').slice(0, 14),
    sdk: `${h.sdk_language || '?'}${h.sdk_version ? '/' + h.sdk_version : ''}`,
    state: hostState(h, nowMs),
    seen: agoText(h.last_seen, nowMs),
    records: Number(h.records_accepted || 0),
    refused: Number(h.records_refused || 0),
    dropped: Number(h.records_dropped || 0),
    leases: Number(h.lease_grants || 0),
  }))
}

export function hostsSummary(rows) {
  const n = rows.length
  const active = rows.filter(r => r.state === 'active').length
  return n === 0 ? 'No embedded host has connected yet.' : `${n} host${n === 1 ? '' : 's'}, ${active} active in the last 5 minutes.`
}

export function leaseText(micros) {
  return money(micros, 'micros')
}

// Snippets for an app that runs the SDK in its own process (Python and Node). Placeholders only: the workspace token is
// ${CC_TOKEN} and the provider key stays in the app's own environment; neither is ever filled in. controlUrl is this
// dashboard's address (the control plane), not the proxy's.
export function embeddedSnippets(controlUrl) {
  const url = String(controlUrl ?? '')
  if (containsProviderKey(url)) return []
  return [
    { id: 'embedded-python', label: 'Python (embedded)',
      text: `# export CC_URL=${url} CC_TOKEN=\${CC_TOKEN}   (a service-principal token for this workspace)\n`
        + 'import anthropic\n'
        + 'from context_compiler.embedded import Runtime\n\n'
        + 'rt = Runtime.from_env()                  # reads CC_URL and CC_TOKEN\n'
        + 'client = rt.wrap(anthropic.Anthropic())  # the provider key stays in your app\'s own environment\n'
        + '# on behalf of a person: with rt.acting_as(user_token=person_token, project="prj_..."): ...' },
    { id: 'embedded-node', label: 'Node (embedded)',
      text: `// export CC_URL=${url} CC_TOKEN=\${CC_TOKEN}   (a service-principal token for this workspace)\n`
        + 'const Anthropic = require(\'@anthropic-ai/sdk\')\n'
        + 'const { Runtime } = require(\'context-compiler/embedded\')\n\n'
        + 'const rt = await Runtime.fromEnv()       // reads CC_URL and CC_TOKEN\n'
        + 'const client = rt.wrap(new Anthropic())  // the provider key stays in your app\'s own environment\n'
        + '// on behalf of a person: await rt.actingAs({ userToken: personToken, project: \'prj_...\' }, () => client.messages.create({ ... }))' },
  ]
}

// StatusBadge props per host state.
export const HOST_BADGE = {
  active: { status: 'active', label: 'Active' },
  idle: { status: 'stale', label: 'Idle' },
  inactive: { status: 'disabled', label: 'Inactive' },
}
