// The guided gallery (grouped by purpose) and the setup drawer. Rust decides the groups (schema.purposes), what leaves, the
// fail-open note and the draft verdict (POST /api/connectors/draft-test); this module only words and gates. No validation here.
import { presetBody, testLine } from './integrations.js'

/** Gallery groups by purpose, in schema order. A group with no preset is kept (it explains itself) unless a search is typed. */
export function purposeGroups(schema, query) {
  const q = String(query || '').trim().toLowerCase()
  const presets = ((schema && schema.presets) || []).filter(p => !q || `${p.title} ${p.sends} ${p.id}`.toLowerCase().includes(q))
  const coming = ((schema && schema.coming) || []).filter(c => !q || `${c.title} ${c.id}`.toLowerCase().includes(q))
  return ((schema && schema.purposes) || [])
    .map(g => ({ ...g, presets: presets.filter(p => p.purpose === g.id), coming: coming.filter(c => c.purpose === g.id) }))
    .filter(g => g.presets.length || g.coming.length || !q)
}

const LEAVES = {
  metadata: 'Metadata only. No prompts, responses or guard messages leave.',
  alert_text: 'Alert text only (rule name, id, run id, the rule message). No prompts or responses.',
  usage_read: 'Read only. Provider usage and cost totals come in; nothing is sent out, and no prompts or responses are involved.',
}

/** The facts a card shows: what leaves, what happens when the destination is down, which secrets it needs, how the target is checked. */
export function cardFacts(p, shared) {
  const hosts = (p.pull && p.pull.hosts) || []
  const egress = p.egress === 'local_file' ? 'Writes to a local file. No network call.'
    : p.egress === 'smtp_host' ? 'Connects to the mail server you name; the host is checked.'
      : p.egress === 'provider_host' ? `Calls only ${hosts.join(', ') || 'the provider'} (checked on every call; a local install may also use a loopback stand-in).`
        : shared ? 'The target is checked on every send: private, loopback and cloud-metadata addresses are refused.'
        : 'The target is checked on every send (strict on a shared install; a local install may reach local addresses).'
  return {
    leaves: LEAVES[p.leaves] || p.data_note || '',
    fail: p.fail_note || '',
    secrets: (p.secret_refs || []).map(n => ((p.asks || []).find(a => a.name === n) || {}).label || n),
    egress,
    // a pull connector reads: what it reads, the permission its key needs, and honest advice about that key
    reads: (p.pull && p.pull.reads) || '',
    permission: (p.pull && p.pull.permission) || '',
    keyAdvice: (p.pull && p.pull.key_advice) || '',
  }
}

/** The /api/connectors/draft-test body. */
export function draftBody(preset, values) {
  const b = presetBody(preset, values)
  return { preset: b.preset, values: b.values }
}

/** Save is allowed once the draft test passed, or when the admin explicitly chooses to save anyway. */
export const canSave = ({ passed, override, busy }) => !busy && (!!passed || !!override)

/** The draft verdict as lines {tone, text}. A secret reference is reported set or not set, its value is never seen. */
export function draftLines(d) {
  if (!d) return []
  const out = []
  if (!d.ok) {
    for (const e of d.errors || []) out.push({ tone: 'bad', text: e.field ? `${e.field}: ${e.message}` : e.message })
    return out
  }
  for (const s of d.secrets || []) out.push({ tone: s.set ? 'ok' : 'warn', text: s.set ? `${s.label}: ${s.reference} is set on the server.` : `${s.label}: ${s.reference} is not set on the server yet. Set it, then test again.` })
  if (d.egress && d.egress.checked) out.push({ tone: d.egress.ok ? 'ok' : 'bad', text: d.egress.ok ? 'The target passed the egress check.' : 'The target was refused by the egress check.' })
  if (d.result) out.push({ tone: d.result.ok ? 'ok' : 'bad', text: testLine(d.result) })
  return out
}

/** Did the draft test pass end to end? */
export const draftPassed = (d) => !!(d && d.ok && d.result && d.result.ok)

/** The banner shown when connectors are off: why, and how to enable (the Features page owns the switch). */
export function offBanner(status) {
  if (!status || status.enabled) return null
  const why = status.reason === 'auto_shared'
    ? 'This is a shared install, where connectors are off until an administrator turns them on.'
    : 'The Connectors setting is off.'
  return { title: 'Connectors are turned off', body: `${why} Nothing is sent anywhere. To enable: open Features, find "Connectors to the tools you already use", and set it to On (CC_CONNECTORS=on). It takes effect immediately; no connector exists until you add one.` }
}

/** One line for a dead letter: metadata only. */
export const deadLine = (d) => `${d.event_class} ${String(d.event_id).slice(0, 24)}: ${String(d.error_class).replace(/_/g, ' ')} after ${d.attempts} ${d.attempts === 1 ? 'try' : 'tries'}`

/** The drawer's note under Test connection: a pull reads one day; a sink sends one marker. */
export const testHint = (p) => (p && p.purpose === 'pull'
  ? 'Makes one small read request for one day, exactly as a pull would. Nothing is saved and no data is stored.'
  : 'Sends one marker event. Nothing is saved and no real data is sent.')

/** One line for a pull run: window, outcome and counts (metadata only). */
export function runLine(r) {
  if (!r) return ''
  const when = String(r.started_at || '').replace('T', ' ').slice(0, 16)
  const win = r.window_start ? `${r.window_start} to ${r.window_end}` : 'no window'
  const what = r.outcome === 'ok' ? `${r.day_rows} day and model rows` : r.outcome === 'nothing' ? 'nothing to store' : r.outcome === 'running' ? 'running' : `failed: ${String(r.error_class || 'unknown').replace(/_/g, ' ')}`
  return `${when} (${r.trigger_kind === 'manual' ? 'Pull now' : 'scheduled'}) ${win}: ${what}, ${r.requests} ${r.requests === 1 ? 'request' : 'requests'}`
}
