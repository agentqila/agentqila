// Pure helpers of the configurable, governed judge editor (no React, no fetch). Rust decides every verdict, threshold, stage
// step, policy refusal, forecast and hash; this file shapes form state from a version body and back, builds dropdown rows from
// GET /api/judges/schema (`config`) and GET /api/judge-policy, and words what the API already answered. Tested with node --test.

export const humanize = (v) => String(v == null ? '' : v).replace(/_/g, ' ')
const rows = (list) => (Array.isArray(list) ? list : []).map((v) => ({ value: String(v), label: humanize(v) }))
const numOrNull = (v) => (String(v == null ? '' : v).trim() === '' || !Number.isFinite(Number(v)) ? null : Number(v))
const text = (v) => (v == null ? '' : String(v))

/** Dropdown and checkbox rows of the definition editor, all from schema.config. Unavailable actions keep their reason. */
export function configOptions(schema) {
  const c = (schema && schema.config) || {}
  const withReason = (list) => (Array.isArray(list) ? list : []).map((a) => ({ value: a.id, label: humanize(a.id), disabled: a.available === false, reason: a.reason || '' }))
  return {
    kinds: rows(c.kinds),
    checkTypes: rows(c.check_types),
    targets: rows(c.check_targets),
    containsOps: rows(c.contains_operators),
    lengthUnits: rows(c.length_units),
    regexMusts: rows(c.regex_musts),
    runModes: rows(c.run_modes),
    storage: rows(c.result_storage),
    failurePolicies: rows(c.failure_policies),
    actions: withReason(c.actions),
    modes: withReason(c.modes),
    models: (Array.isArray(c.models) ? c.models : []).map((m) => ({ value: m.model, label: `${m.model} ($${m.price_in_per_mtok} in / $${m.price_out_per_mtok} out per M)`, provider: m.provider, price_in: m.price_in_per_mtok, price_out: m.price_out_per_mtok })),
    defaults: c.defaults || {},
    limits: c.limits || {},
  }
}

/** The kind of a form: the model-free kinds hide the prompt, provider, model and price. */
export const isFreeKind = (kind) => kind === 'deterministic' || kind === 'webhook'

/** A blank configuration (a new judge) from the schema defaults: scores only, fail-open, async, live. */
export function blankConfig(schema) {
  const d = configOptions(schema).defaults
  return {
    kind: 'llm', pass_threshold: String(d.pass_threshold == null ? 0.5 : d.pass_threshold), on_fail: [], on_pass: [], tag: '', run_mode: d.run_mode || 'live',
    mode: d.mode || 'async', result_storage: d.result_storage || 'score_only', redact_pii: d.redact && d.redact.pii === false ? false : true,
    daily_cap_usd: '', timeout_ms: String(d.timeout_ms || 30000), retries: String(d.retries == null ? 2 : d.retries), breach_connectors: [],
    failure_policy: d.failure_policy || 'fail_open', breach_rate: '', breach_samples: '', tags: [], team: '', agents: [], applications: [],
    check: { type: 'regex', target: 'output', pattern: '', must: 'match', words: [], operator: 'any', case_insensitive: false, unit: 'chars', min: '', max: '', schema: '' },
    webhook: { url: '', secret_env: '' },
  }
}

/** A version body as configuration form state. A body with no `config` is a judge saved before configuration existed: it keeps its old
 *  behaviour, so its reason storage shows as score_and_reason. */
export function configFromBody(body, schema) {
  const base = blankConfig(schema)
  const b = body || {}
  const c = b.config
  if (!c || typeof c !== 'object') return { ...base, result_storage: 'score_and_reason', legacy: true }
  const a = c.actions || {}, sp = c.spend || {}, rel = c.reliability || {}, br = c.breach || {}, ap = c.applies_to || {}, ck = c.check || {}, wh = c.webhook || {}
  return {
    ...base, legacy: false,
    kind: c.kind || 'llm', pass_threshold: text(c.pass_threshold == null ? base.pass_threshold : c.pass_threshold), on_fail: [...(a.on_fail || [])], on_pass: [...(a.on_pass || [])],
    tag: text(a.tag), run_mode: c.run_mode || base.run_mode, mode: c.mode || base.mode, result_storage: c.result_storage || base.result_storage,
    redact_pii: !(c.redact && c.redact.pii === false), daily_cap_usd: text(sp.daily_cap_usd), timeout_ms: text(sp.timeout_ms == null ? base.timeout_ms : sp.timeout_ms),
    retries: text(rel.retries == null ? base.retries : rel.retries), breach_connectors: [...(br.connector_ids || [])], failure_policy: rel.failure_policy || base.failure_policy,
    breach_rate: text(br.min_pass_rate), breach_samples: text(br.min_samples), tags: [...(c.tags || [])], team: text(c.team),
    agents: [...(ap.agents || [])], applications: [...(ap.applications || [])],
    check: { ...base.check, ...ck, words: [...(ck.words || [])], min: text(ck.min), max: text(ck.max), schema: ck.schema ? JSON.stringify(ck.schema, null, 2) : '' },
    webhook: { url: text(wh.url), secret_env: text(wh.secret_env) },
  }
}

const checkBody = (ck) => {
  const out = { type: ck.type, target: ck.target }
  if (ck.type === 'regex') Object.assign(out, { pattern: ck.pattern, must: ck.must, case_insensitive: !!ck.case_insensitive })
  if (ck.type === 'contains') Object.assign(out, { words: [...ck.words], operator: ck.operator, case_insensitive: !!ck.case_insensitive })
  if (ck.type === 'length') {
    Object.assign(out, { unit: ck.unit })
    if (numOrNull(ck.min) != null) out.min = numOrNull(ck.min)
    if (numOrNull(ck.max) != null) out.max = numOrNull(ck.max)
  }
  if (ck.type === 'json_schema') {
    try { out.schema = JSON.parse(ck.schema || '{}') } catch { out.schema = '__invalid__' } // Rust refuses a non-object with bad_schema
  }
  return out
}

/** Configuration form state as `config` of a version body. Empty optional values are left out; Rust refuses what is wrong. */
export function configToBody(f) {
  const c = { kind: f.kind, mode: f.mode, run_mode: f.run_mode, result_storage: f.result_storage, redact: { secrets: true, pii: !!f.redact_pii } }
  if (numOrNull(f.pass_threshold) != null) c.pass_threshold = numOrNull(f.pass_threshold)
  const actions = { on_fail: [...f.on_fail], on_pass: [...f.on_pass] }
  if (f.tag.trim()) actions.tag = f.tag.trim()
  c.actions = actions
  const spend = {}
  if (numOrNull(f.daily_cap_usd) != null) spend.daily_cap_usd = numOrNull(f.daily_cap_usd)
  if (numOrNull(f.timeout_ms) != null) spend.timeout_ms = numOrNull(f.timeout_ms)
  c.spend = spend
  const rel = { failure_policy: f.failure_policy }
  if (numOrNull(f.retries) != null) rel.retries = numOrNull(f.retries)
  c.reliability = rel
  if (numOrNull(f.breach_rate) != null && numOrNull(f.breach_samples) != null) c.breach = { min_pass_rate: numOrNull(f.breach_rate), min_samples: numOrNull(f.breach_samples), ...((f.breach_connectors || []).length ? { connector_ids: [...f.breach_connectors] } : {}) }
  if (f.tags.length) c.tags = [...f.tags]
  if (f.team.trim()) c.team = f.team.trim()
  if (f.agents.length || f.applications.length) c.applies_to = { level: 'run', agents: [...f.agents], applications: [...f.applications] }
  if (f.kind === 'deterministic') c.check = checkBody(f.check)
  if (f.kind === 'webhook') c.webhook = { url: f.webhook.url.trim(), ...(f.webhook.secret_env.trim() ? { secret_env: f.webhook.secret_env.trim() } : {}) }
  return c
}

/** The version body to send: the existing prompt/model fields plus `config`. A model-free kind sends no prompt, provider or price. */
export function bodyWithConfig(base, cfg) {
  const body = isFreeKind(cfg.kind) ? { scale: cfg.kind === 'deterministic' ? 'binary' : (base.scale || 'binary'), labels: [...(base.labels || [])] } : { ...base }
  if (isFreeKind(cfg.kind) && cfg.kind === 'webhook') body.evidence = [...(base.evidence || [])]
  body.config = configToBody(cfg)
  return body
}

// ------------------------------------------------------------------------------------------------------ lifecycle

export const STAGE_TONE = { draft: 'text-gray-300', in_review: 'text-amber-300', approved: 'text-cyan-300', active: 'text-green-400', retired: 'text-gray-500' }

/** The buttons a version offers. The label says what happens; Rust still decides (a refusal comes back as a message). */
export function stageActions(version, { canAuthor, canApprove, you, system } = {}) {
  if (!version || system) return []
  const s = version.stage
  const out = []
  const mine = !!you && [version.created_by, version.edited_by].includes(you)
  if (s === 'draft' && canAuthor) out.push({ id: 'submit', label: 'Submit for review', path: 'submit' })
  if (s === 'in_review' && canAuthor) out.push({ id: 'withdraw', label: 'Withdraw to draft', path: 'withdraw' })
  if (s === 'in_review' && canApprove) out.push({ id: 'approve', label: 'Approve', path: 'approve', blocked: mine ? 'You wrote this version: another approver must approve it.' : '' })
  if (s === 'approved' && canAuthor) out.push({ id: 'activate', label: 'Activate', path: 'activate' })
  if ((s === 'active' || s === 'approved') && canApprove) out.push({ id: 'retire', label: 'Retire', path: 'retire' })
  if (s === 'retired' && canApprove && version.approved_by) out.push({ id: 'rollback', label: 'Roll back to this version', path: 'rollback' })
  return out
}

/** One history line: who did what. */
export function historyLine(v) {
  const parts = [`v${v.version}`, humanize(v.stage || v.state)]
  if (v.edited_by || v.created_by) parts.push(`by ${v.edited_by || v.created_by}`)
  if (v.submitted_by) parts.push(`submitted by ${v.submitted_by}`)
  if (v.approved_by) parts.push(`approved by ${v.approved_by}`)
  return parts.join(' · ')
}

/** A diff entry as text: "config.pass_threshold: 0.5 -> 0.7". Long text values are shortened. */
export function changeLine(c) {
  const show = (x) => { const s = x == null ? 'unset' : typeof x === 'string' ? x : JSON.stringify(x); return s.length > 80 ? `${s.slice(0, 77)}...` : s }
  return `${c.path}: ${show(c.before)} -> ${show(c.after)}`
}

// ------------------------------------------------------------------------------------------------------ dry run, forecast, quality

/** The scripted reply to send with a dry run: a model judge answers {score 1-5}; a webhook {verdict}. */
export function scriptedBody(kind, value) {
  if (kind === 'webhook') return { verdict: value === 'pass' }
  if (kind === 'deterministic') return {}
  return { score: Number(value) || 4 }
}

export function dryRunLines(res) {
  if (!res) return []
  const o = res.outcome || {}
  const out = [`Score: ${res.value == null ? 'none' : Number(res.value).toFixed(2)} against a pass threshold of ${o.threshold}. Verdict: ${humanize(o.verdict)}.`]
  if (o.suppressed) out.push('Test mode: no action is taken.')
  else if ((o.actions || []).length) out.push(`Actions: ${o.actions.map(humanize).join(', ')}${o.tag ? ` (tag ${o.tag})` : ''}.`)
  else out.push('No action is taken.')
  if (res.estimate_usd != null) out.push(`A real call would cost about $${Number(res.estimate_usd).toFixed(4)}. This dry run cost nothing.`)
  return out
}

export function forecastLines(f) {
  const x = f && f.forecast
  if (!x) return []
  if (x.free) return [`About ${Number(x.judged_per_day).toFixed(1)} runs a day would be judged. This judge makes no model call: no cost.`]
  if (!x.known) return [`About ${Number(x.judged_per_day).toFixed(1)} runs a day would be judged. The price is unknown, so the cost cannot be forecast.`]
  const out = [`About ${Number(x.judged_per_day).toFixed(1)} runs a day, $${Number(x.cost_per_call_usd).toFixed(4)} each: about $${Number(x.cost_per_day_usd).toFixed(2)} a day, $${Number(x.cost_per_month_usd).toFixed(2)} a month.`]
  if (x.would_hit_cap) out.push(`That is over the tightest cap ($${Number(x.binding_cap_usd).toFixed(2)} a day): spend would stop there.`)
  return out
}

export const pct = (v) => (typeof v === 'number' && Number.isFinite(v) ? `${(v * 100).toFixed(1)}%` : 'n/a')

/** The lines of a calibration or test-set quality block from Rust's numbers. */
export function qualityLines(q) {
  if (!q) return []
  if (!q.n) return ['No labelled examples were scored.']
  const out = [`${q.n} labelled examples: agreement ${pct(q.agreement)}, precision ${pct(q.precision)}, recall ${pct(q.recall)}, F1 ${pct(q.f1)}, kappa ${q.kappa == null ? 'n/a' : Number(q.kappa).toFixed(2)}.`]
  out.push(q.status === 'calibrated' ? 'Calibrated against these labels.' : q.status === 'uncalibrated' ? `Not calibrated yet: at least ${q.min_labels} labelled examples are needed.` : `Agreement is below the bar (kappa ${q.kappa_bar}).`)
  return out
}

/** Items of a test set as the request: only rows with an answer; a label is 'pass', 'fail' or '' (unlabelled). */
export function setItemsBody(items) {
  return (items || []).filter((i) => text(i.input).trim() && text(i.response).trim()).map((i, n) => {
    const out = { item_id: i.item_id || `item-${n + 1}`, input: i.input, response: i.response }
    if (text(i.context).trim()) out.context = [i.context]
    if (i.label === 'pass') out.human = true
    if (i.label === 'fail') out.human = false
    return out
  })
}

/** Trend rows as bar widths (0-100) so the page draws a bar without arithmetic of its own. */
export const trendBars = (rowsIn) => (rowsIn || []).map((r) => ({ ...r, width: typeof r.pass_rate === 'number' ? Math.round(r.pass_rate * 100) : 0 }))

// ------------------------------------------------------------------------------------------------------ policy

export const POLICY_BLANK = { require_approval: false, allowed_providers: [], allowed_models: [], webhooks_allowed: false, webhook_hosts: [], locked_slugs: [], usable_slugs: [],
  result_storage: '', org_daily_cap_usd: '', workspace_daily_cap_usd: '', per_judge_cap_max_usd: '', rate_limit_per_min: '' }

export function policyForm(p) {
  const x = p || {}
  return {
    ...POLICY_BLANK, require_approval: !!x.require_approval, allowed_providers: [...(x.allowed_providers || [])], allowed_models: [...(x.allowed_models || [])],
    webhooks_allowed: !!x.webhooks_allowed, webhook_hosts: [...(x.webhook_hosts || [])], locked_slugs: [...(x.locked_slugs || [])], usable_slugs: [...(x.usable_slugs || [])],
    result_storage: text(x.result_storage), org_daily_cap_usd: text(x.org_daily_cap_usd), workspace_daily_cap_usd: text(x.workspace_daily_cap_usd),
    per_judge_cap_max_usd: text(x.per_judge_cap_max_usd), rate_limit_per_min: text(x.rate_limit_per_min),
  }
}

export function policyBody(f) {
  const out = { require_approval: !!f.require_approval, webhooks_allowed: !!f.webhooks_allowed }
  for (const k of ['allowed_providers', 'allowed_models', 'webhook_hosts', 'locked_slugs', 'usable_slugs']) out[k] = [...f[k]]
  if (f.result_storage) out.result_storage = f.result_storage
  for (const k of ['org_daily_cap_usd', 'workspace_daily_cap_usd', 'per_judge_cap_max_usd', 'rate_limit_per_min']) if (numOrNull(f[k]) != null) out[k] = numOrNull(f[k])
  return out
}

/** The one sentence under the policy form: what the effective policy means for this workspace. */
export function policySummary(eff) {
  if (!eff) return ''
  const parts = [eff.require_approval ? 'Every judge needs a review and an approval.' : 'Review is optional (webhook judges always need it).']
  parts.push((eff.allowed_models || []).length ? `Models: ${(eff.allowed_models || []).join(', ')}.` : 'Any priced model may be used.')
  if (eff.org_daily_cap_usd != null) parts.push(`Organization cap $${eff.org_daily_cap_usd} a day.`)
  return parts.join(' ')
}
