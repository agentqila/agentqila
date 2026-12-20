// Admin console > Model connections: the pure side of the page (node --test). The Rust core decides everything (cc-models, served by
// /api/models/*): which model is in force, what a model may see, whether a role may be bound, what it costs, whether a small model
// is worth keeping, the Recommended badge. This file only turns those answers into words and request bodies. It owns no option list:
// providers, doors, data classes, content levels and roles all come from GET /api/models/schema.

export const IN_FORCE_NOTE = 'In force today: the model each role uses right now, read from the settings that already exist. These settings still decide.'
export const STORED_NOTE = 'Stored: recorded here, and applies when roles are switched on (coming). The judges, the proxy and the compressor do not follow a stored binding yet.'

const words = (s) => String(s || '').replace(/_/g, ' ')
const cap = (s) => { const t = String(s || ''); return t ? t[0].toUpperCase() + t.slice(1) : '' }
const rolesOf = (schema) => (schema && schema.roles) || []

/** Where the in-force binding came from, in words: the setting names, or the built-in default. */
export function sourceLine(binding) {
  const src = (binding && binding.source) || {}
  const names = (src.set || []).map(x => x && x.name).filter(Boolean)
  if (names.length) return `Decided by the setting${names.length > 1 ? 's' : ''} ${names.join(', ')}`
  if (src.kind === 'default') return 'The built-in default; no setting was changed'
  if (src.kind === 'stored') return 'A stored binding'
  return 'No setting decides this yet'
}

/** What the model may be sent, in the schema's own words. */
export function handlingLine(handling, schema) {
  const help = (schema && schema.handling_help) || {}
  return help[handling] ? `${cap(words(handling))}: ${help[handling]}` : cap(words(handling))
}

/** Cost estimate answer (POST /api/models/cost-estimate) in one line. Unknown is said as unknown, never as nothing. */
export function costLine(est) {
  if (!est) return 'Cost not estimated'
  if (est.known !== true) return 'Cost unknown: no price is set for this model'
  if (est.reason === 'local_free') return 'Free: runs on this machine'
  const d = Number(est.usd_per_day)
  if (!Number.isFinite(d)) return 'Cost unknown'
  return `About ${money(d)} a day at the traffic you entered`
}

export function money(n) {
  if (!Number.isFinite(n)) return 'unknown'
  if (n === 0) return '$0.00'
  return n < 0.01 ? '< $0.01' : `$${n.toFixed(2)}`
}

/** The request for the cost estimate of one role: the in-force connection's own cost table and the traffic the admin assumes. */
export function costBody(binding, connection, traffic) {
  const t = traffic || {}
  const n = (v, d) => (Number.isFinite(Number(v)) && String(v).trim() !== '' ? Number(v) : d)
  return { connection: connection || {}, model: (binding && binding.model) || '', requests_per_day: n(t.requests_per_day, 0),
    avg_in_tokens: n(t.avg_in_tokens, 0), avg_out_tokens: n(t.avg_out_tokens, 0) }
}

export const DEFAULT_TRAFFIC = { requests_per_day: '100', avg_in_tokens: '1000', avg_out_tokens: '200' }

/** Fallback in words. */
export function fallbackLine(binding, role) {
  const f = binding && binding.fallback
  if (f && f.model) return `Falls back to ${f.model}`
  const mode = role && role.fail_mode
  if (mode === 'deterministic') return 'No fallback: the plain compression path is used, the request is never blocked'
  if (mode === 'skip') return 'No fallback: no score that time, retried later'
  return 'No fallback: the caller sees the error'
}

/** The badge from the Rust recommendation ({tier, recommended, reason}): text and tone, or null when there is nothing to say. */
export function recommendBadge(rec) {
  if (!rec || !rec.tier || rec.tier === 'n/a') return null
  if (rec.recommended) return { text: 'Recommended', tone: 'ok', reason: rec.reason || '' }
  if (rec.tier === 'not_recommended') return { text: 'Not recommended', tone: 'warn', reason: rec.reason || '' }
  return { text: 'Works', tone: 'plain', reason: rec.reason || '' }
}

/** Status of a role: in force and allowed, in force but the guard refuses content, or not bound (the default path). */
export function roleStatus(binding, role) {
  if (!binding || !binding.connection_id) return { text: 'Not bound', tone: 'plain', detail: role && role.default_off ? 'Off until you turn it on; the plain path is used.' : 'Nothing is configured; the plain path is used.' }
  const g = binding.guard || {}
  if (g.allow === false) return { text: 'Content not allowed', tone: 'warn', detail: g.reason || 'The data-handling rule stops content reaching this model.' }
  if (binding.active === false) return { text: 'Off', tone: 'plain', detail: 'Bound but turned off.' }
  return { text: 'In force', tone: 'ok', detail: '' }
}

/** One card per role, in the schema's order. `explains` and `costs` are keyed by role id; either may be missing while loading. */
export function roleCards(schema, bindings, explains, costs) {
  const inForce = (bindings && bindings.in_force) || []
  const stored = (bindings && bindings.bindings) || []
  const conns = (bindings && bindings.in_force_connections) || []
  return rolesOf(schema).map(role => {
    const b = inForce.find(x => x.role === role.id) || null
    const st = stored.find(x => x.role === role.id) || null
    const conn = b ? conns.find(c => c.connection_id === b.connection_id) || null : null
    const ex = (explains && explains[role.id]) || null
    const model = b ? (b.model || b.model_note || 'chosen per request') : ''
    return {
      id: role.id, label: role.label, summary: role.summary, defaultOff: !!role.default_off, binding: b, connection: conn,
      model, connectionName: conn ? (conn.name || conn.connection_id) : '', dataClass: conn ? words(conn.data_class) : '',
      status: roleStatus(b, role), source: b ? sourceLine(b) : '', handling: b ? handlingLine(b.handling, schema) : '',
      fallback: fallbackLine(b, role), cost: b && b.model ? costLine(costs && costs[role.id]) : (b ? 'Cost depends on the model the client chooses' : ''),
      badge: recommendBadge(ex && ex.recommendation), explain: ex ? (ex.in_force || []) : [],
      stored: st ? { model: st.model, connectionId: st.connection_id, enabled: st.enabled !== false, text: `${STORED_NOTE} (${st.model || 'a model'} on ${st.connection_id})` } : null,
    }
  })
}

/** The providers of one guided-setup door, in the schema's order. */
export function doorProviders(schema, doorId) {
  const door = ((schema && schema.doors) || []).find(d => d.id === doorId)
  if (!door) return []
  const byId = new Map(((schema && schema.providers) || []).map(p => [p.id, p]))
  return (door.providers || []).map(id => byId.get(id)).filter(Boolean)
}

/** Blank form for a provider: the schema's defaults (endpoint, data class) and nothing else. */
export function blankForm(provider) {
  const p = provider || {}
  const extra = {}
  for (const k of p.extra_fields || []) extra[k] = ''
  return { provider: p.id || '', name: '', endpoint: p.default_endpoint || '', credential: '', data_class: p.default_data_class || 'third_party', content_allowed: 'none',
    models: [], price_in: '', price_out: '', extra }
}

/** The fields the form shows for a provider (from the schema): credential (required, optional, none) and the extra fields. */
export function formFields(provider) {
  const p = provider || {}
  return { credential: p.credential || 'none', extra: p.extra_fields || [], classes: p.allowed_data_classes || [], example: p.credential_example || '', discovery: p.discovery || 'none',
    hosted: !!p.hosted, note: p.note || '' }
}

const price = (v) => { const t = String(v == null ? '' : v).trim(); const n = Number(t); return t !== '' && Number.isFinite(n) ? n : null }

/** The request body that creates a connection. The credential is the reference text as typed; Rust accepts references only and refuses a value. */
export function connectionBody(form) {
  const f = form || {}
  const models = (f.models || []).filter(Boolean)
  const body = { name: String(f.name || '').trim(), provider: f.provider, endpoint: String(f.endpoint || '').trim(), data_class: f.data_class, content_allowed: f.content_allowed || 'none', models }
  if (String(f.credential || '').trim()) body.credential = String(f.credential).trim()
  for (const [k, v] of Object.entries(f.extra || {})) if (String(v || '').trim()) body[k] = String(v).trim()
  const pi = price(f.price_in); const po = price(f.price_out)
  if ((pi !== null || po !== null) && models.length) body.cost_table = Object.fromEntries(models.map(m => [m, { price_in: pi, price_out: po }]))
  return body
}

/** Refusals from the API (`{error, message, errors:[{field, message}]}`) as lines the page shows next to the form: the Rust wording, unchanged. */
export function errorLines(resp) {
  if (!resp) return []
  const errs = Array.isArray(resp.errors) ? resp.errors : []
  const lines = errs.map(e => (e && e.message ? (e.field ? `${e.field}: ${e.message}` : e.message) : '')).filter(Boolean)
  if (lines.length) return lines
  return [resp.message || resp.error || 'The request was refused.']
}

/** The Test verdict, in words only: ok or not, the help sentence from the core, and the latency band. Never a reply text, never a key. */
export function testWords(result) {
  if (!result) return { tone: 'plain', text: 'Not tested yet' }
  const speed = result.latency_bucket ? ` (${words(result.latency_bucket)})` : ''
  return { tone: result.ok ? 'ok' : 'error', text: `${result.ok ? 'Works' : 'Did not work'}: ${result.message || (result.ok ? 'the connection answered' : 'the test did not succeed')}${result.ok ? speed : ''}` }
}

/** The models of a discovery answer as dropdown options: id, with the size when the core read one. */
export function modelOptions(discovery) {
  return ((discovery && discovery.models) || []).map(m => {
    const id = typeof m === 'string' ? m : m.id
    const bits = []
    if (m && m.params_b) bits.push(`${m.params_b}B`)
    if (m && m.size_bytes) bits.push(`${(m.size_bytes / 1e9).toFixed(1)} GB`)
    return { value: id, label: bits.length ? `${id} (${bits.join(', ')})` : id }
  })
}

/** Local discovery in words. */
export function discoveryWords(d) {
  if (!d) return ''
  if (d.supported === false) return 'This provider does not list its models; type the model names.'
  const n = (d.models || []).length
  return n ? `Found ${n} model${n === 1 ? '' : 's'}.` : 'Nothing found. Is the local server running? Nothing is scanned: only this machine\'s usual address is asked.'
}

/** The connections a role may be bound to: stored ones, then the setting-derived ones (read-only, listed for context). */
export function connectionChoices(list) {
  const stored = ((list && list.connections) || []).map(c => ({ value: c.connection_id, label: `${c.name} (${words(c.data_class)})`, models: c.models || [] }))
  return stored
}

/** Body of the bind check and of the bind itself. Blank cap and blank fallback are left out (none). */
export function bindBody(form) {
  const f = form || {}
  const body = { role: f.role, connection_id: f.connection_id, model: f.model }
  if (f.handling) body.handling = f.handling
  const cap = price(f.spend_cap_usd_day)
  if (cap !== null) body.spend_cap_usd_day = cap
  if (f.fallback_connection_id && f.fallback_model) body.fallback = { connection_id: f.fallback_connection_id, model: f.fallback_model }
  return body
}

/** The bind check verdict in words: allowed (with its warnings) or refused with the reason from the core. */
export function verdictWords(v) {
  if (!v) return null
  const warnings = (v.warnings || []).map(w => w.message).filter(Boolean)
  if (v.allow) return { tone: 'ok', headline: `Allowed. The model may be sent: ${words(v.handling)}.`, warnings, code: v.code }
  return { tone: 'error', headline: `Refused: ${v.reason || 'the data-handling rule does not allow it'}`, warnings, code: v.code }
}

/** Body of the "Is a small model worth it?" helper. Blank facts stay out, so the core says "insufficient data" instead of guessing. */
export function slmBody(form) {
  const f = form || {}
  const body = {}
  for (const k of ['samples', 'saved_tokens', 'latency_ms', 'cost_usd', 'quality_delta', 'upstream_price_in_per_mtok']) {
    const n = price(f[k])
    if (n !== null) body[k] = n
  }
  return body
}

/** The helper's verdict in plain language. */
export function slmWords(r) {
  if (!r) return null
  const head = { keep: 'Keep it: it is worth it on this traffic.', not_worth_it: 'Not worth it on your traffic.', insufficient_data: 'Not enough information yet.' }[r.verdict] || 'No verdict.'
  const net = Number.isFinite(Number(r.net_usd_per_use)) && r.net_usd_per_use !== null ? ` Net ${money(Number(r.net_usd_per_use))} per use.` : ''
  return { tone: r.verdict === 'keep' ? 'ok' : r.verdict === 'not_worth_it' ? 'warn' : 'plain', text: `${head} ${r.reason || ''}${net}`.trim() }
}

/** A connection row for the list: name, provider, class, whether its credential reference resolves, the last test. */
export function connectionRow(c, schema) {
  const prov = ((schema && schema.providers) || []).find(p => p.id === c.provider)
  const cred = c.credential_ref ? (c.credential_resolves === false ? `${c.credential_ref} (not set on this server)` : c.credential_ref) : 'none needed'
  const lt = c.last_test || null
  const last = lt && lt.ok === true ? 'Last test worked' : lt && lt.ok === false ? 'Last test failed' : 'Not tested yet'
  return { id: c.connection_id, name: c.name, provider: prov ? prov.label : c.provider, dataClass: words(c.data_class), credential: cred, models: (c.models || []).length,
    enabled: c.enabled !== false, lastTest: last }
}
