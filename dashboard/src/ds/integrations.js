// Pure helpers for Admin > Integrations. The server (Rust: cc-integrations) decides everything: which kinds exist, their fields
// and fixed sets (served by GET /api/connectors/schema), what a valid config is, health and the Test verdict. This module only
// groups rows into tabs, turns the schema into form fields (a fixed set is a dropdown), builds the request body and words what
// the server sent. No validation lives here.

/** Tabs by family, in the order the schema lists them: [{id, label, kinds, rows}]. A family with no kind is left out. */
export function tabsOf(schema, connectors) {
  const kinds = (schema && schema.kinds) || []
  const rows = connectors || []
  return ((schema && schema.families) || [])
    .map(f => ({
      id: f.id,
      label: f.label,
      kinds: kinds.filter(k => k.family === f.id),
      rows: rows.filter(c => (kinds.find(k => k.id === c.kind) || {}).family === f.id),
    }))
    .filter(t => t.kinds.length)
}

export const kindOf = (schema, id) => ((schema && schema.kinds) || []).find(k => k.id === id) || null

const choices = (opts) => (opts || []).map(o => ({ value: o, label: o }))

/** CreateDialog fields for one kind. Fixed sets are selects built from the schema; a secret is a reference box, never a value box. */
export function fieldsFor(kind, workspaces) {
  const out = [{ name: 'name', label: 'Name', type: 'text', required: true, help: 'Shown in the list and the audit log.' }]
  if (kind.scopes.length > 1) {
    out.push({ name: 'scope', label: 'Applies to', type: 'select', required: true, default: kind.scopes[0], options: choices(kind.scopes).map(o => ({ value: o.value, label: o.value === 'org' ? 'The organization' : 'One workspace' })) })
    out.push({ name: 'workspace_id', label: 'Workspace', type: 'select', required: false, options: (workspaces || []).map(w => ({ value: w.id, label: w.name || w.id })), help: 'Only for "One workspace".' })
  }
  for (const f of kind.fields) {
    const base = { name: `cfg_${f.name}`, label: f.label, required: !!f.required, help: f.help }
    if (f.type === 'choice') out.push({ ...base, type: 'select', options: choices(f.options) })
    else if (f.type === 'int') out.push({ ...base, type: 'number', min: f.min, max: f.max })
    else if (f.type === 'secret_ref') out.push({ ...base, type: 'text', placeholder: 'env:NAME or file:/path', help: `${f.help} A reference, never the value.` })
    else if (f.type === 'header_refs') out.push({ ...base, type: 'textarea', placeholder: 'X-Token = env:NAME', help: 'One header per line: Name = reference (env:NAME or file:/path).' })
    else out.push({ ...base, type: 'text' })
  }
  if ((kind.failure_modes || []).length > 1) {
    out.push({ name: 'failure_mode', label: 'When the destination is down', type: 'select', default: kind.default_failure_mode, required: true,
      options: kind.failure_modes.map(m => ({ value: m, label: m === 'fail_open' ? 'Keep going, count what is dropped' : 'Refuse the audited action' })) })
  }
  return out
}

/** Lines "Name = ref" to {Name: ref}; a malformed line is kept under its own text so the server refuses it. */
export function headerLines(text) {
  const h = {}
  for (const line of String(text || '').split('\n')) {
    const t = line.trim()
    if (!t) continue
    const i = t.indexOf('=')
    if (i < 0) h[t] = ''
    else h[t.slice(0, i).trim()] = t.slice(i + 1).trim()
  }
  return h
}

/** The POST body from the dialog's values. Blank optional fields are left out; numbers are numbers. */
export function bodyFrom(kind, values) {
  const config = {}
  for (const f of kind.fields) {
    const v = values[`cfg_${f.name}`]
    if (v === undefined || v === null || String(v).trim() === '') continue
    config[f.name] = f.type === 'header_refs' ? headerLines(v) : f.type === 'int' ? Number(v) : typeof v === 'string' ? v.trim() : v
  }
  const body = { kind: kind.id, name: String(values.name || '').trim(), scope: values.scope || kind.scopes[0], config }
  if (body.scope === 'workspace') body.workspace_id = values.workspace_id || ''
  if (values.failure_mode) body.failure_mode = values.failure_mode
  return body
}

/** The server's field errors as plain lines (it never echoes a value). */
export function errorLines(body) {
  const errs = (body && Array.isArray(body.errors) && body.errors) || []
  if (!errs.length) return [(body && body.message) || 'The request was refused.']
  return errs.map(e => (e.field ? `${e.field}: ${e.message}` : e.message))
}

const HEALTH = {
  disabled: { text: 'Off', tone: 'plain' },
  idle: { text: 'Waiting for the first event', tone: 'info' },
  healthy: { text: 'Healthy', tone: 'ok' },
  degraded: { text: 'Degraded', tone: 'warn' },
  failing: { text: 'Failing', tone: 'bad' },
}

/** {text, tone} for a health state; one the server adds later is shown as it is, never guessed. */
export const healthOf = (h) => HEALTH[h && h.state] || { text: (h && h.state) || 'Unknown', tone: 'plain' }

/** One line of counters, with the evidence warning when events were dropped. */
export function countsLine(h) {
  if (!h) return ''
  const parts = [`${h.delivered || 0} sent`, `${h.queued || 0} waiting`]
  if (h.dropped) parts.push(`${h.dropped} dropped`)
  if (h.dead_lettered) parts.push(`${h.dead_lettered} gave up`)
  if (h.last_error_class) parts.push(`last error: ${String(h.last_error_class).replace('_', ' ')}`)
  return parts.join(', ')
}

const LATENCY = { lt_100ms: 'under 100 ms', lt_500ms: 'under half a second', lt_2s: 'under 2 seconds', gte_2s: '2 seconds or more' }

/** The Test verdict in words: status only, never what the destination said. */
export function testLine(res) {
  if (!res) return ''
  const t = LATENCY[res.latency_bucket] || ''
  return res.ok ? `Test passed${t ? `, answered in ${t}` : ''}.` : `Test failed: ${String(res.error_class || 'unknown').replace(/_/g, ' ')}${t ? ` (${t})` : ''}.`
}

// -- Preset gallery (E5). The presets, their inputs and the config they build come from Rust (schema.presets and
// POST /api/connectors/from-preset); nothing here knows a vendor. --

/** Presets grouped by family (schema order), filtered by a search text over title, what it sends and the id. */
export function galleryOf(schema, query) {
  const q = String(query || '').trim().toLowerCase()
  const presets = ((schema && schema.presets) || []).filter(p => !q || `${p.title} ${p.sends} ${p.id}`.toLowerCase().includes(q))
  return ((schema && schema.families) || []).map(f => ({ id: f.id, label: f.label, presets: presets.filter(p => p.family === f.id) })).filter(g => g.presets.length)
}

/** CreateDialog fields for a preset: only the values it asks for (a fixed set is a dropdown; a secret is a reference box). */
export function presetFields(preset) {
  const out = [{ name: 'name', label: 'Name', type: 'text', required: true, default: preset.title, help: 'Shown in the list and the audit log.' }]
  for (const a of preset.asks || []) {
    const base = { name: `ask_${a.name}`, label: a.label, required: !!a.required, help: a.help, default: a.default || undefined }
    if (a.type === 'choice') out.push({ ...base, type: 'select', options: (a.options || []).map(o => ({ value: o, label: o })) })
    else if (a.type === 'secret_ref') out.push({ ...base, type: 'text', placeholder: 'env:NAME or file:/path', help: `${a.help} A reference, never the value.` })
    else out.push({ ...base, type: 'text' })
  }
  return out
}

/** The POST /api/connectors/from-preset body. Blank optional values are left out. */
export function presetBody(preset, values) {
  const out = {}
  for (const a of preset.asks || []) {
    const v = values[`ask_${a.name}`]
    if (v !== undefined && v !== null && String(v).trim() !== '') out[a.name] = String(v).trim()
  }
  return { preset: preset.id, name: String(values.name || preset.title).trim(), values: out }
}

/** How a preset was verified, in words (untested_live: the shape follows the vendor documentation but was never called live). */
export const testedLine = (p) => (p && p.tested === 'stub' ? 'Delivery tested against a local stand-in for the service.' : 'Follows the vendor documentation; not yet tried against the live service.')

/** The delivery health strip over all connectors; null when there are none. */
export function stripOf(rows) {
  const r = rows || []
  if (!r.length) return null
  const sum = (k) => r.reduce((n, c) => n + ((c.health && c.health[k]) || 0), 0)
  const st = (s) => r.filter(c => c.health && c.health.state === s).length
  return { total: r.length, on: r.filter(c => c.enabled).length, failing: st('failing'), degraded: st('degraded'), delivered: sum('delivered'), dropped: sum('dropped'), gaveUp: sum('dead_lettered') }
}

/** One sentence for the strip. */
export function stripLine(s) {
  if (!s) return ''
  const bits = [`${s.on} of ${s.total} on`, `${s.delivered} delivered`]
  if (s.failing) bits.push(`${s.failing} failing`)
  if (s.degraded) bits.push(`${s.degraded} degraded`)
  if (s.dropped) bits.push(`${s.dropped} dropped`)
  if (s.gaveUp) bits.push(`${s.gaveUp} gave up`)
  return bits.join(', ')
}
