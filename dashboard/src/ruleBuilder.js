/* Rule builder helpers for the Guard page: pure functions over rule JSON and the engine's catalogue. They never
   decide whether a rule is valid or what it means — the Rust engine does (rulesWasm.js); they only build the JSON the
   user is editing and map the engine's errors back onto the form. */
import { apiFetch } from './api.js'
import { arr, num, fmtWhen } from './runsShared.js'

export const RULE_FIELDS = ['id', 'name', 'enabled', 'mode', 'on', 'scope', 'filters', 'when', 'then', 'cooldown_s', 'once', 'repeat', 'priority']

export const isBuiltin = (rule) => String((rule && rule.id) || '').startsWith('builtin.')
/* builtin.moderation.<category>: on/off, mode and actions are editable; the condition is fixed. */
export const isModerationRule = (rule) => String((rule && rule.id) || '').startsWith('builtin.moderation.')

export function ruleOnly(rule) {
  const out = {}
  for (const k of RULE_FIELDS) if (rule && typeof rule === 'object' && rule[k] !== undefined) out[k] = rule[k]
  return out
}

export function uniqueId(base, ids) {
  const taken = new Set(arr(ids))
  const clean = String(base || '').toLowerCase().replace(/[^a-z0-9._:-]+/g, '-').replace(/^-+|-+$/g, '') || 'rule'
  if (!taken.has(clean)) return clean
  for (let i = 2; ; i++) if (!taken.has(`${clean}-${i}`)) return `${clean}-${i}`
}

export const defaultLeaf = () => ({ metric: 'session.cost_usd', op: '>', value: 10 })

export function newRule(ids) {
  // a spend warning: it warns on crossing $10 and at each doubling, at most once per turn (repeat crossing / double)
  return { id: uniqueId('my-rule', ids), name: 'My rule', enabled: true, mode: 'shadow', on: 'before_request', scope: 'session',
    when: { all: [defaultLeaf()] }, then: [{ action: 'warn' }], cooldown_s: 0, repeat: { mode: 'crossing', step: 'double' }, priority: 100 }
}

export function fromTemplate(t, ids) {
  const r = ruleOnly(t.rule)
  return { ...r, id: uniqueId(r.id, ids), when: normalizeWhen(r.when) }
}

/* ── condition tree: groups are {all: [...]} / {any: [...]}; a row may be wrapped in {not: ...}; paths are child
   indices from the root group, and every step looks through a `not` wrapper ── */
export function groupKind(node) {
  if (node && Array.isArray(node.all)) return 'all'
  if (node && Array.isArray(node.any)) return 'any'
  if (node && node.not) return 'not'
  return 'leaf'
}

export function normalizeWhen(when) {
  const k = groupKind(when)
  return k === 'all' || k === 'any' ? when : { all: when ? [when] : [] }
}

export function kids(node) {
  const k = groupKind(node)
  return k === 'all' || k === 'any' ? node[k] : []
}

const withKids = (node, list) => ({ [groupKind(node)]: list })

export function rawAt(when, path) {
  let node = when
  for (const i of path) {
    if (groupKind(node) === 'not') node = node.not
    node = kids(node)[i]
  }
  return node
}

export function updateAt(node, path, fn) {
  if (groupKind(node) === 'not') return { not: updateAt(node.not, path, fn) }
  if (!path.length) return fn(node)
  const [i, ...rest] = path
  const list = kids(node).slice()
  list[i] = updateAt(list[i], rest, fn)
  return withKids(node, list)
}

export function removeAt(when, path) {
  const i = path[path.length - 1]
  return updateAt(when, path.slice(0, -1), (g) => withKids(g, kids(g).filter((_, j) => j !== i)))
}

export function toggleNot(when, path) {
  const i = path[path.length - 1]
  return updateAt(when, path.slice(0, -1), (g) => withKids(g, kids(g).map((c, j) => {
    if (j !== i) return c
    return groupKind(c) === 'not' ? c.not : { not: c }
  })))
}

export const addLeaf = (when, path, leaf = defaultLeaf()) => updateAt(when, path, (g) => withKids(g, [...kids(g), leaf]))
export const addGroup = (when, path) => updateAt(when, path, (g) => withKids(g, [...kids(g), { any: [defaultLeaf()] }]))
export const setGroupKind = (when, path, kind) => updateAt(when, path, (g) => ({ [kind]: kids(g) }))

/* The engine's field path of the node at `path` (e.g. when.all[1].not.any[0]). */
export function condField(when, path) {
  let node = when
  let f = 'when'
  for (const i of path) {
    if (groupKind(node) === 'not') { f += '.not'; node = node.not }
    const k = groupKind(node)
    f += `.${k}[${i}]`
    node = node[k][i]
  }
  if (groupKind(node) === 'not') f += '.not'
  return f
}

/* ── catalogue ── */
export function metricsFor(cat, trigger) {
  const groups = new Map()
  for (const m of arr(cat && cat.metrics)) {
    if (!arr(m.triggers).includes(trigger) || m.builtin_only) continue
    const g = String(m.name).split('.')[0]
    if (!groups.has(g)) groups.set(g, [])
    groups.get(g).push(m)
  }
  return [...groups].map(([group, metrics]) => ({ group, metrics }))
}

export const metricDef = (cat, name) => arr(cat && cat.metrics).find((m) => m.name === name) || null

export function opsFor(cat, name) {
  const m = metricDef(cat, name)
  return m ? arr(cat.ops && cat.ops[m.type]) : []
}

export const actionsFor = (cat, trigger) => arr(cat && cat.actions).filter((a) => arr(a.triggers).includes(trigger))
/* The actions a rule may offer: `redact` belongs to moderation rules only, and a moderation rule offers its first
   action from what its category allows (the floor always blocks; self-harm never blocks or redacts), then notify,
   tag or audit. Other rules keep the trigger's list without `redact`. */
const MOD_FIRST = ['warn', 'redact', 'block']
const MOD_EXTRAS = ['notify', 'tag', 'audit']
export function actionsForRule(cat, rule) {
  const all = actionsFor(cat, rule && rule.on)
  if (!isModerationRule(rule)) return all.filter((a) => a.name !== 'redact')
  const category = String(rule.id).slice('builtin.moderation.'.length)
  const first = category === 'sexual_minors' ? ['block'] : category === 'self_harm' ? ['warn'] : MOD_FIRST
  return all.filter((a) => first.includes(a.name) || MOD_EXTRAS.includes(a.name))
}
export const actionDef = (cat, name) => arr(cat && cat.actions).find((a) => a.name === name) || null

/* ── values: text the user typed → JSON the engine checks (a non-number stays text, so the engine reports it) ── */
export function coerceValue(type, op, text) {
  const one = (t) => {
    const s = String(t).trim()
    if (type === 'number') return s !== '' && Number.isFinite(Number(s)) ? Number(s) : s
    if (type === 'bool') return s === 'true' ? true : s === 'false' ? false : s
    return String(t)
  }
  if (op === 'in') return String(text).split(',').map((p) => p.trim()).filter((p) => p !== '').map(one)
  return one(text)
}

export const valueText = (v) => (Array.isArray(v) ? v.join(', ') : v === null || v === undefined ? '' : String(v))

export function newAction(def) {
  const a = { action: def.name }
  for (const p of arr(def.params)) {
    if (!p.required) continue
    if (p.default !== null && p.default !== undefined) a[p.name] = p.default
    else a[p.name] = p.type === 'integer' ? Math.max(1, num(p.min)) : ''
  }
  return a
}

export function setParam(action, p, text) {
  const next = { ...action }
  const s = String(text)
  if (s.trim() === '' && !p.required) { delete next[p.name]; return next }
  next[p.name] = p.type === 'integer' && /^-?\d+$/.test(s.trim()) ? Number(s.trim()) : s
  return next
}

/* ── safety: request-changing and throttling rules start in shadow; enforcing them asks first ── */
export const CACHE_WARNING = 'Changing the model, effort, thinking or compression mid-session makes the provider re-cache the whole conversation once (about the cache-write price of the full prompt).'

export const requestChanging = (cat, rule) => arr(rule && rule.then).map((a) => actionDef(cat, a.action)).filter((d) => d && (d.changes_request || d.kind === 'throttle'))
export const cacheWarnings = (cat, rule) => arr(rule && rule.then).map((a) => actionDef(cat, a.action)).filter((d) => d && d.cache_cost_warning).map((d) => d.label)

export function enforceConfirm(cat, rule, before = null) {
  if (!rule || rule.mode === 'shadow' || rule.enabled === false) return null
  const changing = requestChanging(cat, rule)
  if (!changing.length) return null
  if (before && before.mode !== 'shadow' && before.enabled !== false && JSON.stringify(before.then) === JSON.stringify(rule.then)) return null
  const cache = cacheWarnings(cat, rule)
  return `This rule will change or hold back real requests (${changing.map((d) => d.label).join(', ')}).${cache.length ? ` ${CACHE_WARNING}` : ''} Turn it on?`
}

/* ── built-in rules: only the threshold (empty = off) and enabled change, so the rule stays canonical ── */
const leafOf = (rule) => { const w = rule && rule.when; return w && Array.isArray(w.all) ? w.all[0] : w }

export const builtinThreshold = (rule) => valueText(leafOf(rule) && leafOf(rule).value)

export function setBuiltinThreshold(rule, text) {
  const s = String(text).trim()
  const value = s === '' ? null : Number.isFinite(Number(s)) ? Number(s) : s
  const w = rule.when
  const when = Array.isArray(w.all) ? { all: [{ ...w.all[0], value }, ...w.all.slice(1)] } : { ...w, value }
  return { ...rule, when }
}

/* ── repeat: how often a warning speaks again (the engine validates it and decides what it means) ── */
export const REPEAT_MODES = [
  { mode: 'crossing', label: 'On crossing' },
  { mode: 'per_turn', label: 'Once per turn' },
  { mode: 'every_request', label: 'Every request' },
]
/* Built-in rules whose repeat defaults to crossing / double when the rule has none (the catalogue names them). */
const CROSSING_DEFAULTS = ['builtin.session_usd', 'builtin.subagent_usd', 'builtin.day_usd', 'builtin.session_turns']

/* {mode, step} of a rule's repeat; an absent repeat reads as its default. */
export function repeatOf(rule, cat = null) {
  const r = rule && rule.repeat
  if (typeof r === 'string') return { mode: r, step: r === 'crossing' ? 'double' : '' }
  if (r && typeof r === 'object') return { mode: String(r.mode || ''), step: r.mode === 'crossing' ? String(r.step || 'double') : '' }
  const defaults = arr(cat && cat.repeat && cat.repeat.crossing_default_rules)
  const ids = defaults.length ? defaults : CROSSING_DEFAULTS
  return ids.includes(rule && rule.id) ? { mode: 'crossing', step: 'double' } : { mode: 'every_request', step: '' }
}

/* The rule with its repeat set: crossing carries a step ("double" or "+<amount>"). */
export function setRepeat(rule, mode, step = 'double') {
  return { ...rule, repeat: mode === 'crossing' ? { mode, step: step || 'double' } : { mode } }
}

/* "+20" -> "20"; "double" -> "". */
export const stepAmount = (step) => (String(step || '').startsWith('+') ? String(step).slice(1) : '')

/* The rule as the editor asks the engine about its repeat (engine.repeatView): with every_request, so a crossing the
   condition cannot carry does not make the question itself invalid. The answer's `applies` says whether repeat can
   hold the rule back at all (never for blocks, stops, request changes and throttles); `metric` is what a crossing
   would watch (null: nothing). */
export const repeatProbe = (rule) => setRepeat(ruleOnly(rule), 'every_request')

/* A crossing the user did not choose (the new-rule default) falls back to every_request once the condition has no
   number to watch (e.g. the metric became request.model), instead of becoming a validation error. Same object when
   nothing changes. */
export function fitRepeat(rule, view, touched) {
  if (touched || !view || view.metric || repeatOf(rule).mode !== 'crossing') return rule
  return setRepeat(rule, 'every_request')
}

/* Built-in block rules (and the stop rule) have no repeat: a block stops every request. Moderation rules have none
   either: they report every occurrence (the engine rejects any other repeat). */
export const repeatEditable = (rule) => !isModerationRule(rule)
  && (!isBuiltin(rule) || !(String(rule.id).endsWith('.block') || rule.id === 'builtin.stopped'))

/* One line on the repeat for the form. */
export function repeatSummary(rp) {
  if (rp.mode === 'crossing') {
    const again = rp.step === 'double' ? 'again at each doubling' : `again every ${stepAmount(rp.step) || '?'} above it`
    return `warns when the value first crosses the threshold, ${again}, at most once per turn`
  }
  if (rp.mode === 'per_turn') return 'warns at most once per turn'
  return 'warns on every request the condition holds'
}

/* ── engine errors onto the form ── */
export function errorsByField(errors) {
  const out = {}
  for (const e of arr(errors)) {
    const k = String(e.field || '')
    ;(out[k] = out[k] || []).push(String(e.message))
  }
  return out
}

/* Messages for the node at `prefix` itself and its own keys (metric/op/value/action/params), not its children. */
export function errorsAt(byField, prefix) {
  const out = []
  for (const [k, msgs] of Object.entries(byField || {})) {
    const rest = k === prefix ? '' : k.startsWith(prefix + '.') ? k.slice(prefix.length + 1) : null
    if (rest === null || rest.includes('[')) continue
    for (const m of msgs) out.push(rest ? `${rest}: ${m}` : m)
  }
  return out
}

/* ── rule list ── */
export function sortRuleRows(rules) {
  const list = arr(rules).slice()
  const custom = list.filter((r) => !isBuiltin(r)).sort((x, y) => String(y.updated_at || '').localeCompare(String(x.updated_at || '')) || String(x.id).localeCompare(String(y.id)))
  return [...list.filter(isBuiltin), ...custom]
}

export function ruleRowSummary(r) {
  return {
    status: arr(r.errors).length ? 'error' : r.enabled === false ? 'off' : r.active === false ? 'not running' : 'on',
    mode: r.mode === 'shadow' ? 'shadow' : 'enforce',
    kind: isBuiltin(r) ? 'built-in' : 'custom',
    actions: arr(r.then).map((a) => a.action).join(', '),
    counts: `${num(r.fired_7d)} fired · ${num(r.would_fire_7d)} would fire (7 d)`,
    last: r.last_fired_at ? fmtWhen(r.last_fired_at) : 'never',
  }
}

/* POST /api/rules (the server validates again and refuses an invalid rule with its errors). */
export async function saveRule(rule, fetcher = apiFetch) {
  const r = await fetcher('/api/rules', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(ruleOnly(rule)) })
  let body = null
  try { body = await r.json() } catch { body = null }
  if (r.ok && body && body.ok) return { ok: true, id: body.id, version: body.version }
  return { ok: false, error: (body && body.error) || `save failed (HTTP ${r.status})`, errors: arr(body && body.errors) }
}

/* ── JSON import/export: the whole file is checked (with the rules already there) before anything is saved ── */
export const exportRules = (rules) => JSON.stringify({ rules: sortRuleRows(rules).map(ruleOnly) }, null, 2)

export function parseImport(text) {
  let v
  try { v = JSON.parse(text) } catch (e) { return { rules: [], error: `not JSON: ${e.message}` } }
  const list = Array.isArray(v) ? v : v && Array.isArray(v.rules) ? v.rules : null
  if (!list) return { rules: [], error: 'expected a JSON array of rules or {"rules": [...]}' }
  const bad = list.findIndex((r) => !isObj(r))
  if (bad >= 0) return { rules: [], error: `rule ${bad + 1} in the file is not an object` }
  return { rules: list.map(ruleOnly), error: '' }
}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

export async function importPlan(engine, imported, existing) {
  const ids = new Set(imported.map((r) => r.id).filter((i) => typeof i === 'string'))
  const others = arr(existing).filter((r) => isObj(r) && !ids.has(r.id)).map(ruleOnly)
  // the existing rules are checked only so duplicate ids and the 200-rule cap count; their own errors are not ours
  const res = await engine.validate([...others, ...imported])
  const seen = new Set()
  const errors = []
  for (const e of arr(res.errors)) {
    let rid = e.rule_id
    const m = /^#(\d+)$/.exec(String(rid || ''))
    if (m) {
      const j = Number(m[1]) - others.length // "#N" indexes the combined list: relabel by position in the file
      if (j < 0) continue
      rid = `#${j}`
    } else if (rid && !ids.has(rid)) continue
    const key = `${rid}|${e.field}|${e.message}`
    if (seen.has(key)) continue
    seen.add(key)
    errors.push({ ...e, rule_id: rid })
  }
  return { ok: errors.length === 0, errors, rules: imported }
}

/* saves in order and stops at the first failure; a throw (network error) is reported like a refusal */
export async function saveAll(rules, fetcher = apiFetch) {
  const saved = []
  for (const r of rules) {
    let res
    try { res = await saveRule(r, fetcher) } catch (e) { res = { ok: false, error: `request failed: ${e && e.message ? e.message : e}`, errors: [] } }
    if (!res.ok) return { ok: false, saved, failed: r.id, notSaved: rules.slice(saved.length + 1).map((x) => x.id), error: res.error, errors: res.errors }
    saved.push(r.id)
  }
  return { ok: true, saved }
}

/* One question before anything is saved: how many imported rules enforce, and which stored rules (built-ins too) get replaced. */
export function importConfirm(cat, imported, existing) {
  const have = new Map(arr(existing).filter(isObj).map((r) => [r.id, r]))
  const live = imported.filter((r) => r.mode !== 'shadow' && r.enabled !== false)
  const overwritten = imported.filter((r) => have.has(r.id)).map((r) => r.id)
  if (!live.length && !overwritten.length) return null
  const parts = []
  if (live.length) {
    const hints = live.map((r) => enforceConfirm(cat, r, have.get(r.id) || null)).filter(Boolean)
    parts.push(`${live.length} imported rule${live.length === 1 ? ' is' : 's are'} in enforce mode and will act on real requests${hints.length ? ` (${hints.length} change or hold back requests${hints.some((h) => h.includes(CACHE_WARNING)) ? `. ${CACHE_WARNING}` : ''})` : ''}.`)
  }
  if (overwritten.length) parts.push(`These existing rules will be overwritten: ${overwritten.join(', ')}.`)
  return `${parts.join(' ')} Import now?`
}

/* Never throws: every failure comes back as {ok:false, saved, error, errors} (+ failed / notSaved after a part-way stop).
   `confirm(plan)` runs after the whole-file check and before any save; returning false cancels with nothing saved. */
export async function runImport(engine, text, existing, fetcher = apiFetch, confirm = null) {
  try {
    const p = parseImport(text)
    if (p.error) return { ok: false, saved: [], error: p.error, errors: [] }
    const plan = await importPlan(engine, p.rules, existing)
    if (!plan.ok) return { ok: false, saved: [], error: 'nothing imported: fix these errors first', errors: plan.errors }
    if (confirm && !(await confirm(plan))) return { ok: false, saved: [], cancelled: true, error: 'import cancelled: nothing imported', errors: [] }
    return await saveAll(plan.rules, fetcher)
  } catch (e) {
    return { ok: false, saved: [], error: `import failed: ${e && e.message ? e.message : e}`, errors: [] }
  }
}

/* ── channels: secrets stay on the server; a blank URL on an existing webhook keeps the stored one ── */
export const CHANNEL_KINDS = ['webhook', 'desktop', 'statusline']
export const WEBHOOK_FORMATS = ['slack', 'teams', 'json']

export function channelDraft(ch) {
  const c = ch || {}
  const cfg = c.config || {}
  return { id: c.id || '', kind: c.kind || 'webhook', url: '', maskedUrl: cfg.url || '', format: cfg.format || 'slack', isNew: !ch }
}

export function channelBody(d) {
  const url = String(d.url || '').trim()
  const config = d.kind === 'webhook' ? { format: d.format, ...(url ? { url } : {}) } : {}
  return { id: String(d.id).trim(), kind: d.kind, config }
}

/* ── firings ── */
export function firingRow(f) {
  const run = f.root_run_id || f.run_id || ''
  const fmt = (v) => (typeof v === 'number' ? String(Math.round(v * 100) / 100) : String(v))
  return {
    key: String(f.id), when: fmtWhen(f.created_at), rule: f.rule_name || f.rule_id, mode: f.mode, trigger: f.trigger,
    outcome: f.outcome, runId: run, runUrl: run ? `/runs/${run}` : '',
    matched: Object.entries(f.matched || {}).slice(0, 6).map(([k, v]) => `${k}=${fmt(v)}`).join(', '),
    actions: arr(f.actions).map((a) => `${a.action}${a.outcome ? ` (${a.outcome})` : ''}`).join(', '),
  }
}

export function firingsUrl({ rule = '', run = '', limit = 100 } = {}) {
  const q = new URLSearchParams()
  if (rule) q.set('rule', rule)
  if (run) q.set('run', run)
  q.set('limit', String(limit))
  return `/api/rules/firings?${q}`
}
