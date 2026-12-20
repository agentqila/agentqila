// Pure helpers of the Judges, Rules, Collections and Judge log pages (no React, no fetch). Rust decides every verdict, cap, sample
// and hash; this file only builds dropdown rows from GET /api/judges/schema, shapes request bodies from form state, and words
// what the API already answered. Tested with node --test.

import { fmtMoney } from '../../ds/format.js'
import { blankConfig, bodyWithConfig, configFromBody } from './judgesConfigLogic.js'

export const FLAG = 'judges_rules'
export const SETTINGS_HREF = '/settings/evaluation'

/** The Judges feature flag from the catalog context object (GET /api/catalog/context): on only when it is exactly true. */
export const flagOn = (ctx) => !!ctx && ctx.judges_rules === true

/** "ordinal_1_5" -> "ordinal 1 5": a readable option label for a schema value. */
export const humanize = (v) => String(v == null ? '' : v).replace(/_/g, ' ')

const rows = (list) => (Array.isArray(list) ? list : []).map((v) => ({ value: String(v), label: humanize(v) }))

/** Every dropdown / checkbox list of the pages, built only from the schema answer. Missing lists are empty, never invented. */
export function optionsFrom(schema) {
  const s = schema || {}
  return {
    scales: rows(s.scales),
    scopes: rows((Array.isArray(s.creatable_scope_kinds) ? s.creatable_scope_kinds : (Array.isArray(s.scope_kinds) ? s.scope_kinds : [])).filter((k) => k !== 'system')),
    providers: rows(s.providers),
    triggers: rows(s.triggers),
    evidence: rows(s.evidence),
    filterFields: rows(s.filter_fields),
    freeMetrics: rows(s.free_metrics),
    memberKinds: rows(s.member_kinds),
    targetKinds: rows(s.target_kinds),
    executionStates: rows(s.execution_states),
  }
}

export const limitsOf = (schema) => (schema && schema.limits) || {}
export const defaultCap = (schema) => limitsOf(schema).default_rule_cap_usd

/** Money for a small figure: "$0.0123", "$0.00" for zero, "n/a" without a number. */
export function fmtUsd(v) {
  return fmtMoney(v, { empty: 'n/a', fine: 4 })
}

export const fmtPct = (v) => (typeof v === 'number' && Number.isFinite(v) ? `${(v * 100).toFixed(1)}%` : 'n/a')

/** Banners a page shows from the schema answer, in order. Each {id, tone, text, link?}. */
export function bannersFor(schema) {
  const out = []
  if (!schema) return out
  if (schema.judging_mode !== 'content') out.push({ id: 'judging-off', tone: 'warn', text: 'Judging is off here', detail: 'No judge model is called until judging is set to content in Settings > Evaluation.', link: { label: 'Open Settings > Evaluation', to: SETTINGS_HREF } })
  if (schema.kill_switch) out.push({ id: 'kill-switch', tone: 'error', text: 'The judge kill switch is on', detail: 'Every judge call is refused, including tests and applying a collection. Rules keep their settings.' })
  if (schema.can_write === false) out.push({ id: 'read-only', tone: 'info', text: 'Read-only view', detail: 'Your role can look at judges, rules and collections but not change them.' })
  return out
}

export const canWrite = (schema) => !!schema && schema.can_write === true

/** Whether a model-calling button may be used, and why not. */
export function modelCallGate({ schema, busy = false, items = 1 }) {
  if (!canWrite(schema)) return { ok: false, reason: 'Only workspace admins can run this.' }
  if (schema && schema.kill_switch) return { ok: false, reason: 'The kill switch is on: no judge calls.' }
  if (busy) return { ok: false, reason: 'Running.' }
  if (!(items >= 1)) return { ok: false, reason: 'Add at least one item.' }
  return { ok: true, reason: '' }
}

/** The label of a model-calling button's cost note. `perCall` is the API's estimate per judge call (null = unknown price). */
export function costNote(perCall, items) {
  const n = Math.max(0, Number(items) || 0)
  const noun = n === 1 ? 'item' : 'items'
  if (perCall == null || !Number.isFinite(Number(perCall))) return `This calls the judge model on ${n} ${noun}. The price is unknown, so the cost cannot be estimated; spend is still capped by every cap.`
  return `This calls the judge model on ${n} ${noun} and costs about ${fmtUsd(perCall)} per call, capped by the rule, judge and workspace caps.`
}

// ------------------------------------------------------------------------------------------------------ dirty guard

/** Has the form changed from what was loaded? A deep compare of plain data. */
export function isDirty(initial, current) {
  return JSON.stringify(initial == null ? null : initial) !== JSON.stringify(current == null ? null : current)
}

// ------------------------------------------------------------------------------------------------------ judges

export const BLANK_JUDGE = {
  name: '', slug: '', description: '', scope_kind: 'workspace', scope_id: '',
  prompt: '', evidence: [], provider: '', model: '', scale: '', labels: [], price_in: '', price_out: '',
}

const priceText = (v) => (v == null || v === '' ? '' : String(v))

/** A blank judge form whose dropdowns start on the first schema option. */
export function blankJudge(schema) {
  const o = optionsFrom(schema)
  const pick = (r, pref) => (r.find((x) => x.value === pref) || r[0] || { value: '' }).value
  return { ...BLANK_JUDGE, scope_kind: pick(o.scopes, 'workspace'), provider: pick(o.providers, 'default'), scale: pick(o.scales), cfg: blankConfig(schema) }
}

/** A version body (from the API) as form state. */
export function formFromBody(body, schema) {
  const b = body || {}
  return {
    cfg: configFromBody(b, schema),
    prompt: String(b.prompt || ''), evidence: Array.isArray(b.evidence) ? [...b.evidence] : [], provider: String(b.provider || ''),
    model: String(b.model || ''), scale: String(b.scale || ''), labels: Array.isArray(b.labels) ? [...b.labels] : [],
    price_in: priceText(b.price_in_per_mtok), price_out: priceText(b.price_out_per_mtok),
  }
}

/** Form state as a version body. Providers `stub` and `default` carry no price; a blank price is left out (Rust refuses it). */
export function bodyFromForm(f) {
  const body = { prompt: f.prompt, evidence: [...f.evidence], provider: f.provider, model: f.provider === 'stub' ? 'stub' : f.provider === 'default' ? '' : f.model, scale: f.scale, labels: [...f.labels] }
  if (f.provider !== 'stub' && f.provider !== 'default') {
    const pin = Number(f.price_in), pout = Number(f.price_out)
    if (String(f.price_in).trim() !== '' && Number.isFinite(pin)) body.price_in_per_mtok = pin
    if (String(f.price_out).trim() !== '' && Number.isFinite(pout)) body.price_out_per_mtok = pout
  }
  return body
}

/** The body to save: the prompt and model fields plus the configuration (a model-free kind leaves the prompt and model out). */
export const fullBody = (f) => (f.cfg ? bodyWithConfig(bodyFromForm(f), f.cfg) : bodyFromForm(f))

/** Does the provider need a model name and a price typed by the author? */
export const needsModel = (provider) => provider !== 'stub' && provider !== 'default' && provider !== ''

/** The create request of a judge: metadata plus its first body. */
export function createJudgeBody(f) {
  const out = { name: f.name.trim(), slug: f.slug.trim(), description: f.description, scope_kind: f.scope_kind, body: f.cfg ? fullBody(f) : bodyFromForm(f) }
  if ((f.scope_kind === 'application' || f.scope_kind === 'agent') && f.scope_id.trim()) out.scope_id = f.scope_id.trim()
  return out
}

export const slugOf = (name) => String(name || '').toLowerCase().trim().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40)

export const isSystem = (j) => !!j && j.scope_kind === 'system'
export const isPublished = (v) => !!v && v.state === 'published'
export const shortHash = (h) => (h ? String(h).slice(0, 12) : '')

/** Which version actions apply to the latest version of a judge. */
export function versionActions(judge, latest, schema) {
  const w = canWrite(schema) && !isSystem(judge) && judge && judge.status !== 'archived'
  return {
    edit: !!w && !!latest && latest.state === 'draft' && latest.stage !== 'in_review',
    publish: !!w && !!latest && latest.state === 'draft' && latest.stage !== 'in_review',
    newDraft: !!w && !!latest && latest.state !== 'draft',
    archive: !!w,
    fork: canWrite(schema) && isSystem(judge),
  }
}

/** The lines of an API refusal: its message plus each field error or each rule named (an "in use" refusal lists the rules). */
export function errorLines(data) {
  if (!data || typeof data !== 'object') return ['The request failed.']
  const out = []
  if (data.message || data.error) out.push(String(data.message || data.error))
  for (const e of Array.isArray(data.errors) ? data.errors : []) {
    if (e && e.name && e.rule_id) out.push(`Used by rule: ${e.name}`)
    else if (e && e.message) out.push(e.field ? `${e.field}: ${e.message}` : String(e.message))
    else if (typeof e === 'string') out.push(e)
  }
  return out
}

/** A judge list row: the cells a table shows. */
export function judgeRow(j) {
  const latest = Array.isArray(j.versions) && j.versions[0] ? j.versions[0] : null
  return {
    id: j.judge_id, name: j.name, scope: isSystem(j) ? 'built-in' : `${j.scope_kind}${j.scope_id && j.scope_kind !== 'workspace' ? `: ${j.scope_id}` : ''}`,
    owner: j.owner || '', version: `v${j.latest_version}`, state: latest ? latest.state : '', status: j.status, system: isSystem(j),
  }
}

// ------------------------------------------------------------------------------------------------------ rules

export const BLANK_RULE = { name: '', scope_kind: 'workspace', scope_id: '', trigger: '', target_kind: '', target_id: '', target_version: '', sample_pct: '', daily_cap_usd: '', priority: '0', filters: {} }

export function blankRule(schema) {
  const o = optionsFrom(schema)
  const first = (r, pref) => (r.find((x) => x.value === pref) || r[0] || { value: '' }).value
  return { ...BLANK_RULE, scope_kind: first(o.scopes, 'workspace'), trigger: first(o.triggers), target_kind: first(o.targetKinds, 'judge'), filters: {} }
}

export function formFromRule(r) {
  return {
    name: r.name || '', scope_kind: r.scope_kind || 'workspace', scope_id: r.scope_id || '', trigger: r.trigger || '', target_kind: r.target_kind || '',
    target_id: r.target_id || '', target_version: r.target_version == null ? '' : String(r.target_version), sample_pct: r.sample_pct == null ? '' : String(r.sample_pct),
    daily_cap_usd: r.daily_cap_usd == null ? '' : String(r.daily_cap_usd), priority: String(r.priority == null ? 0 : r.priority), filters: { ...(r.filters || {}) },
  }
}

const numOrNull = (v) => (String(v).trim() === '' || !Number.isFinite(Number(v)) ? null : Number(v))

/** Form state as the rule request (create and preview). Empty filter lists are left out. */
export function ruleBody(f) {
  const filters = {}
  for (const [k, v] of Object.entries(f.filters || {})) if (Array.isArray(v) && v.length) filters[k] = v
  const out = { name: f.name.trim(), scope_kind: f.scope_kind, trigger: f.trigger, target_kind: f.target_kind, target_id: f.target_id, filters, priority: numOrNull(f.priority) || 0 }
  const v = numOrNull(f.target_version), p = numOrNull(f.sample_pct), c = numOrNull(f.daily_cap_usd)
  if (v != null) out.target_version = v
  if (p != null) out.sample_pct = p
  if (c != null) out.daily_cap_usd = c
  if ((f.scope_kind === 'application' || f.scope_kind === 'agent') && f.scope_id.trim()) out.scope_id = f.scope_id.trim()
  return out
}

/** The preview request: the rule body without a name (the API substitutes one). Needs a target and a sample; else null. */
export function previewBody(f) {
  const b = ruleBody(f)
  if (!b.target_id || b.target_version == null || b.sample_pct == null) return null
  return b
}

/** The required daily cap is missing or not a positive number. */
export const capMissing = (f) => { const c = numOrNull(f.daily_cap_usd); return c == null || !(c > 0) }

/** A rule's filter summary: "agents: a, b · tags: x", or "all runs". Field order follows the schema. */
export function filterSummary(filters, schema) {
  const f = filters || {}
  const order = Array.isArray(schema && schema.filter_fields) ? schema.filter_fields : Object.keys(f)
  const parts = order.filter((k) => Array.isArray(f[k]) && f[k].length).map((k) => `${k}: ${f[k].join(', ')}`)
  return parts.length ? parts.join(' · ') : 'all runs'
}

/** {kind: on|off|paused, label} of a rule from the API's `status` ("on", "off", "paused: cap"). */
export function ruleState(rule) {
  const s = String((rule && rule.status) || '')
  if (s.startsWith('paused')) return { kind: 'paused', label: s }
  if (s === 'on' || (!s && rule && rule.enabled)) return { kind: 'on', label: 'on' }
  return { kind: 'off', label: 'off' }
}

export const STATE_TONE = { on: 'text-green-400', off: 'text-gray-400', paused: 'text-amber-300' }

/** Which of Enable / Disable / Resume apply. A rule paused by a cap needs Resume (Enable alone keeps the pause). */
export function ruleActions(rule, schema) {
  const w = canWrite(schema)
  const st = ruleState(rule)
  return { enable: w && st.kind === 'off', disable: w && st.kind === 'on', resume: w && st.kind === 'paused' }
}

export const targetLabel = (r) => `${r.target_kind === 'collection' ? 'collection ' : ''}${r.target_id}@v${r.target_version}`

/** The words of the live preview, all from the API's numbers. */
export function previewLines(p) {
  if (!p) return []
  if (p.known_price === false) return [`About ${Number(p.eligible_per_day || 0).toFixed(1)} runs a day are eligible. The model price is unknown, so the cost cannot be previewed.`]
  const out = [`About ${Number(p.eligible_per_day || 0).toFixed(1)} runs a day are eligible, ${Number(p.judged_per_day || 0).toFixed(1)} judged, about ${fmtUsd(p.cost_per_day_usd)} a day.`]
  if (p.would_hit_cap) out.push(`That is over the daily cap: spend would stop at ${fmtUsd(p.capped_cost_per_day_usd)} a day.`)
  if (p.sampling_ceiling_ok === false) out.push('This sample is above the sampling ceiling and needs a cheaper preview.')
  return out
}

export const previewErrors = (p) => (p && Array.isArray(p.errors) ? p.errors.map((e) => (e.field ? `${e.field}: ${e.message}` : e.message)) : [])

// ------------------------------------------------------------------------------------------------------ collections

export const blankMember = (schema) => {
  const o = optionsFrom(schema)
  return { kind: (o.memberKinds.find((x) => x.value === 'judge') || o.memberKinds[0] || { value: '' }).value, id: '', version: '', pass_bar: '0.7', weight: '1' }
}

export function membersToForm(members) {
  return (Array.isArray(members) ? members : []).map((m) => ({ kind: m.kind, id: m.id || '', version: m.version == null ? '' : String(m.version), pass_bar: String(m.pass_bar == null ? 0.5 : m.pass_bar), weight: String(m.weight == null ? 1 : m.weight) }))
}

/** Ordered members as the request: a judge member pins a version; a metric member has none. */
export function membersBody(rowsIn) {
  return (rowsIn || []).map((m) => {
    const out = { kind: m.kind, id: m.id, pass_bar: numOrNull(m.pass_bar) == null ? 0 : numOrNull(m.pass_bar), weight: numOrNull(m.weight) == null ? 1 : numOrNull(m.weight) }
    if (m.kind === 'judge' && numOrNull(m.version) != null) out.version = numOrNull(m.version)
    return out
  })
}

/** Move member `i` by `d` (-1 up, +1 down); out of range returns the list unchanged. */
export function moveMember(list, i, d) {
  const j = i + d
  if (i < 0 || j < 0 || i >= list.length || j >= list.length) return list
  const out = [...list]
  ;[out[i], out[j]] = [out[j], out[i]]
  return out
}

export function createCollectionBody(f, members) {
  const out = { name: f.name.trim(), slug: f.slug.trim(), description: f.description || '', scope_kind: f.scope_kind, members: membersBody(members) }
  if ((f.scope_kind === 'application' || f.scope_kind === 'agent') && f.scope_id && f.scope_id.trim()) out.scope_id = f.scope_id.trim()
  return out
}

/** The items of a test or an apply: only rows with both a question and an answer. */
export function itemsBody(items) {
  return (items || []).filter((i) => String(i.input).trim() && String(i.response).trim()).map((i, n) => {
    const out = { item_id: i.item_id || `item-${n + 1}`, input: i.input, response: i.response }
    if (String(i.context || '').trim()) out.context = i.context
    return out
  })
}

/** The words of an apply verdict from Rust's rows: "passes" or "does not pass", then one line per member. */
export function verdictLines(v) {
  if (!v) return []
  const head = v.pass ? 'The collection passes.' : 'The collection does not pass.'
  const rowsOut = (Array.isArray(v.members) ? v.members : []).map((m) => `${m.name}: ${m.score == null ? 'no score' : Number(m.score).toFixed(2)} against ${Number(m.pass_bar).toFixed(2)}${m.pass === true ? ' passes' : m.pass === false ? ' fails' : ''}`)
  return [head, ...rowsOut]
}

// ------------------------------------------------------------------------------------------------------ log

export const PAGE_SIZE = 50

/** The execution log URL. Only non-empty filters go in. `format` is '' or 'csv'. */
export function executionsUrl({ state = '', judge = '', rule = '', agent = '', limit = PAGE_SIZE, offset = 0, format = '' } = {}) {
  const q = []
  for (const [k, v] of [['state', state], ['judge', judge], ['rule', rule], ['agent', agent]]) if (v) q.push(`${k}=${encodeURIComponent(v)}`)
  q.push(`limit=${limit}`, `offset=${offset}`)
  if (format) q.push(`format=${format}`)
  return `/api/judge-executions?${q.join('&')}`
}

/** A failed or dead rule execution can be put back in the queue. */
export const canRetry = (row, schema) => canWrite(schema) && !(schema && schema.kill_switch) && !!row && (row.state === 'failed' || row.state === 'dead') && row.trigger === 'rule'

export function pageInfo(total, limit, offset) {
  const t = Number(total) || 0, l = Math.max(1, Number(limit) || PAGE_SIZE), o = Math.max(0, Number(offset) || 0)
  return { from: t === 0 ? 0 : o + 1, to: Math.min(t, o + l), total: t, prev: o > 0 ? Math.max(0, o - l) : null, next: o + l < t ? o + l : null }
}

export const stateText = (row) => (row.skip_code ? `${row.state}: ${row.skip_code}` : row.error_code ? `${row.state}: ${row.error_code}` : row.state)

/** The top strip of the log from GET /api/judge-spend: label/value pairs, all from the answer. */
export function spendStrip(sp) {
  if (!sp) return []
  const ws = sp.workspace || {}
  return [
    { id: 'workspace', label: 'Workspace today', value: `${fmtUsd(ws.spent_usd)} of ${fmtUsd(ws.cap_usd)}` },
    { id: 'kill', label: 'Kill switch', value: sp.kill_switch ? 'on' : 'off' },
    { id: 'queue', label: 'Queue depth', value: String(sp.queue_depth == null ? 0 : sp.queue_depth) },
    { id: 'errors', label: 'Error rate (24h)', value: fmtPct(sp.error_rate) },
  ]
}

export const ruleSpendLine = (r) => `${r.name}: ${fmtUsd(r.spent_usd)} of ${fmtUsd(r.cap_usd)}${r.paused_reason ? ` (paused: ${r.paused_reason})` : r.enabled ? '' : ' (off)'}`
