// Action card helpers (decision record 2026-11-29-action-center). The server (Rust, GET /api/actions and
// GET /api/runs/{id}/actions) ranks, rolls up, escalates and decides every state; nothing here ranks, sums or classifies.
// These helpers only turn the server's fields into the words and buttons of a card, and a button into the body of
// POST /api/actions/{key}/state. Colour is never the only carrier: every pill has its word.

export const LEVEL_LABEL = { user: 'Personal', workspace: 'Workspace', department: 'Department', org: 'Organization', local: 'This install' }
/** The fixed set of the kind dropdown (a select, not typing). */
export const KIND_LABEL = {
  safety: 'Safety', incident: 'Incident', stuck: 'Stuck run', shadow_tool: 'Shadow tool', guard_limit: 'Limit', enforcement: 'Guard',
  quality: 'Quality', tool_failure: 'Tool failures', coverage: 'Coverage', cost: 'Cost', cache_miss: 'Cache misses', latency: 'Slow tools',
}
export const KINDS = Object.keys(KIND_LABEL)
export const kindLabel = (k) => KIND_LABEL[k] || String(k || 'Other')

export const SEVERITY_LABEL = { info: 'Info', low: 'Low', medium: 'Medium', high: 'High', critical: 'Critical' }
/** Different glyph per severity so the level survives without colour. */
export const SEVERITY_GLYPH = { info: '○', low: '●', medium: '▲', high: '■', critical: '◆' }
export const SEVERITY_CLASS = {
  info: 'text-gray-300 border-white/20', low: 'text-gray-200 border-white/20', medium: 'text-amber-300 border-amber-400/40',
  high: 'text-red-300 border-red-400/40', critical: 'text-red-200 border-red-400/70',
}
export const severityLabel = (s) => SEVERITY_LABEL[s] || 'Info'
export const severityClass = (s) => SEVERITY_CLASS[s] || SEVERITY_CLASS.info

/** The fixed set of dismissal reasons (the server stores the text; it feeds the ranker's confidence). */
export const DISMISS_REASONS = ['Not a problem here', 'Already handled', 'Too noisy', 'Will not fix', 'Evidence is wrong']

export const arr = (v) => (Array.isArray(v) ? v : [])

const money = (v) => {
  const n = Number(v)
  if (!Number.isFinite(n)) return '$0'
  const a = Math.abs(n)
  return a >= 100 ? `$${n.toFixed(0)}` : a >= 1 ? `$${n.toFixed(2)}` : a > 0 ? `$${n.toFixed(3)}` : '$0'
}
const minutes = (s) => {
  const m = Math.round(Number(s) / 60)
  return m >= 120 ? `${Math.round(m / 60)} h` : `${m} min`
}

/** The impact line: dollars in the producer's own basis (a weekly sum, or an estimate for the one run), else time, else nothing priced. */
export function impactLine(a) {
  const i = (a && a.impact) || {}
  const usd = Number(i.usd_per_week) || 0
  if (usd > 0) return i.basis === 'run' ? `${money(usd)} on this run` : `${money(usd)} / week`
  if (Number(i.time_lost_s) > 0) return `${minutes(i.time_lost_s)} lost`
  return 'No $ estimate'
}

export const ownerLabel = (a) => `Owner: ${LEVEL_LABEL[(a && (a.effective_owner || a.owner_scope)) || ''] || 'You'}`

/** "Detected in: run 7d1e2f3a" from `run:<id>` / `workspace`; when the action lists the leaves that share the cause, their names follow
 *  ("Detected in: workspace / payments-agent, ledger-sync +1"). Only names the server sent; none are invented. */
export function detectedLabel(a) {
  const v = detectedValue(a)
  return v ? `Detected in: ${v}` : ''
}

/** A sealed/redacted stub or a null-like placeholder is not a name (the server drops these; this is the second line of defence). */
export const isStubName = (x) => /^\s*(\[(sealed|redacted)|(null|none|unknown|n\/a|-)\s*$)/i.test(String(x == null ? '' : x))

/** The value half of the Detected-in fact: "run 7d1e2f3a" or "workspace / Bash, web_search +1"; '' when nothing was detected. */
export function detectedValue(a) {
  const d = String((a && a.detected_at) || '')
  if (!d) return ''
  const [kind, id] = d.split(':')
  const where = id ? `${kind} ${id.slice(0, 8)}` : kind
  const clean = (l) => l.map((x) => String(x || '').trim()).filter((x) => x && !isStubName(x))
  const assets = clean(arr(a && a.detected_assets))
  const names = assets.length ? assets : clean(arr(a && a.instances).map((x) => x && x.label))
  const shown = names.slice(0, 2).join(', ')
  const more = names.length > 2 ? ` +${names.length - 2}` : ''
  return `${where}${shown ? ` / ${shown}${more}` : ''}`
}

/** The value half of the Owner fact: "Personal". */
export const ownerValue = (a) => ownerLabel(a).replace(/^Owner: /, '')

/** The facts block: label over value, only the ones there is something to say for. `full` is the hover text. */
export function factsOf(a, compact = false) {
  const out = [{ id: 'owner', label: 'Owner', value: ownerValue(a), full: ownerLabel(a) }]
  const d = detectedValue(a)
  if (d) out.push({ id: 'detected', label: 'Detected in', value: d, full: detectedLabel(a) })
  const t = compact ? '' : targetText(a)
  if (t) out.push({ id: 'expected', label: 'Expected', value: t, full: `Expected: ${t}` })
  return out
}

/** "Affects 3 runs" / "Affects 2 turns" (the unit comes from where the instances link to). */
export function affectsLabel(a) {
  const list = arr(a && a.instances)
  if (!list.length) return ''
  const turns = list.every((x) => /[?&]turn=/.test(String(x.link || '')))
  const unit = turns ? 'turn' : 'run'
  return `Affects ${list.length} ${unit}${list.length === 1 ? '' : 's'}`
}

const EXPECTED = { down: 'lower', up: 'higher' }
/** The closing-loop line: what is measured, when, and which way it should move. */
export function checkLine(a, days) {
  const v = (a && a.verify) || {}
  if (!v.metric) return ''
  const base = a && a.state && a.state.baseline
  // the figure recorded when the person acted is the "from"; the target value is not produced, so none is invented
  const from = base !== null && base !== undefined && Number.isFinite(Number(base)) ? ` (from ${Number(base).toLocaleString('en-US')} when you acted)` : ''
  const goal = v.target && v.target.text ? v.target.text : EXPECTED[v.expected] || 'changed'
  return `We will check: ${v.metric}, ${days || 7} days after you act. Expected: ${goal}${from}`
}

/** "#1": the server's position by impact among the open actions (Rust `rank`); '' once the action is not open. */
export const rankLabel = (a) => (a && Number.isInteger(a.rank) && a.rank > 0 ? `#${a.rank}` : '')
/** The verify target the server stored ("from 57% to under 5%"); '' when it sent none. */
export const targetText = (a) => String((a && a.verify && a.verify.target && a.verify.target.text) || '')

/** "Confidence 72%" for the hover of the impact figure; '' when the server gave none. */
export function confidenceTitle(a) {
  const c = Number(a && a.confidence)
  return Number.isFinite(c) && c > 0 ? `Confidence ${Math.round(c * 100)}%` : ''
}

/** The closing stepper (wireframe board 4): Open, Accepted (owner set), Done, Checking N days, Verified (saved $X).
 *  Each step is `done`, `current` or `todo`. A snoozed or dismissed action is on a side exit, not on the path: null. */
export function stepsOf(a, days) {
  const phase = a && a.phase
  const at = { open: 0, accepted: 1, done: 3, checking: 3, verify_due: 3, verified: 5 }[phase]
  if (at === undefined) return null
  const own = LEVEL_LABEL[(a && (a.effective_owner || a.owner_scope)) || ''] || 'You'
  const labels = ['Open', `Accepted · owner ${own}`, 'Done', `Checking · ${days || 7} days`, phaseLabel(a, days) === 'Verified' || phase !== 'verified' ? 'Verified' : phaseLabel(a, days)]
  return labels.map((label, i) => ({ id: ['open', 'accepted', 'done', 'checking', 'verified'][i], label, state: i < at ? 'done' : i === at ? 'current' : 'todo' }))
}

/** The Result row of a verified card: expected (the estimate), measured (what the check found), percent of expected.
 *  Null until the server stored a realised figure; the percentage is only a ratio of those two numbers. */
export function resultRow(a) {
  const s = (a && a.state) || {}
  if (!a || a.phase !== 'verified' || s.realised_usd === null || s.realised_usd === undefined) return null
  const exp = Number(a.impact && a.impact.usd_per_week) || 0
  const got = Number(s.realised_usd) || 0
  return { expected: exp > 0 ? `${money(exp)}/wk` : 'No $ estimate', measured: `${money(got)}/wk`, pct: exp > 0 ? `${Math.round((got / exp) * 100)}% of expected` : '' }
}

/** Display tab of a phase: open (open + accepted), snoozed, done (done, checking, verify due, verified), dismissed. */
export function tabOf(a) {
  switch (a && a.phase) {
    case 'snoozed': return 'snoozed'
    case 'done': case 'checking': case 'verify_due': case 'verified': return 'done'
    case 'dismissed': return 'dismissed'
    default: return 'open'
  }
}
export const TABS = [['open', 'Open'], ['snoozed', 'Snoozed'], ['done', 'Done and verified']]

/** The words of the closing flow: Open -> Accepted -> Done -> Checking N days -> Verified: saved $X. */
export function phaseLabel(a, days) {
  const s = (a && a.state) || {}
  switch (a && a.phase) {
    case 'accepted': return 'Accepted'
    case 'snoozed': return 'Snoozed'
    case 'dismissed': return 'Dismissed'
    case 'done': case 'checking': return `Checking ${days || 7} days`
    case 'verify_due': return 'Ready to verify'
    case 'verified': return s.realised_usd !== null && s.realised_usd !== undefined ? `Verified: saved ${money(s.realised_usd)}` : 'Verified'
    default: return 'Open'
  }
}

/** The buttons of a card in its phase. `primary` is the one fix button; the rest are secondary. `reason` marks a button that
 *  needs a reason chosen first. Escalate appears only when the action has a level above its owner. */
export function buttonsFor(a, days) {
  const snooze = { id: 'snooze', label: `Snooze ${days || 7} days`, kind: 'secondary' }
  const dismiss = { id: 'dismiss', label: 'Dismiss…', kind: 'secondary', reason: true }
  const esc = a && a.escalates_to && !a.escalated ? [{ id: 'escalate', label: 'Escalate', kind: 'secondary' }] : []
  const fix = a && a.fix && a.fix.target ? { id: 'fix', label: a.fix.label || 'Open', kind: 'primary', href: a.fix.target } : null
  switch (a && a.phase) {
    case 'accepted': return [{ id: 'done', label: 'Mark done', kind: 'primary' }, ...(fix ? [{ ...fix, kind: 'secondary' }] : []), snooze, dismiss, ...esc]
    case 'snoozed': case 'dismissed': return [{ id: 'reopen', label: 'Reopen', kind: 'secondary' }]
    case 'open': return [...(fix ? [fix] : [{ id: 'accept', label: 'Accept', kind: 'primary' }]), snooze, dismiss, ...esc]
    default: return []
  }
}

/** POST /api/actions/{key}/state body for a button. The first press of the fix button records "accept". */
export function stateBody(buttonId, a, extra = {}) {
  const action = buttonId === 'fix' ? 'accept' : buttonId
  const body = { action, kind: (a && a.kind) || '' }
  const v = a && a.state && a.state.version
  if (Number.isInteger(v) && v > 0) body.expected_version = v
  if (extra.runId) body.run_id = String(extra.runId).toLowerCase()
  if (action === 'dismiss') body.reason = String(extra.reason || '')
  return body
}
export const stateUrl = (id) => `/api/actions/${encodeURIComponent(String(id))}/state`

/** Strip: the server's push set (the top three open actions of the viewer's level), in rank order. */
export function topActions(data, n = 3) {
  const by = new Map(arr(data && data.actions).map((a) => [a.id, a]))
  const ids = arr(data && data.push)
  return ids.map((id) => by.get(id)).filter(Boolean).slice(0, n)
}

/** The list at a level: the tab's actions, optionally of one kind. */
export function visibleActions(data, { tab = 'open', kind = '' } = {}) {
  return arr(data && data.actions).filter((a) => tabOf(a) === tab && (!kind || a.kind === kind))
}

/** "Below you": the roll-up of each lower level, counts and dollars only (never a list). */
export function belowRows(data) {
  const b = (data && data.below) || {}
  return Object.keys(b).map((level) => ({ level, label: LEVEL_LABEL[level] || level, actions: b[level].actions, usd: b[level].usd_per_week, worst: b[level].worst }))
}
/** One "Below you" pill (wireframe board 3): "Payments · 5 open · ▲ High". Money only when the producer priced it. */
export const belowPill = (r) => [r.label, `${r.actions} open`, r.worst ? `${SEVERITY_GLYPH[r.worst] || '○'} ${severityLabel(r.worst)}` : '', r.usd > 0 ? `${money(r.usd)}/wk` : ''].filter(Boolean).join(' · ')

/** "from Personal, Workspace": the levels the escalated actions came up from. */
export const escalatedFrom = (list) => [...new Set(arr(list).map((a) => LEVEL_LABEL[a.owner_scope] || a.owner_scope).filter(Boolean))].join(', ')
export const belowText = (r) => `${r.label}: ${r.actions} ${r.actions === 1 ? 'action' : 'actions'}${r.usd > 0 ? `, ${money(r.usd)} / week` : ''}`

/** The count for the sidebar entry: what the viewer owns and has open. Null until the server answered. */
export const openCount = (data) => (data && data.yours && Number.isInteger(data.yours.actions) ? data.yours.actions : null)

// ---- Preview effect (wireframe `preview before acting`) -------------------------------------------------------------------
// The server (Rust, POST /api/actions/{key}/preview) simulates the fix over recorded request sizes and decides every state, range,
// confidence and the Apply gate. These helpers only word its answer and build the request. Nothing here computes a saving.

/** Action ids a preview exists for (mirrors cc_analytics::preview::FIX_ACTION_PREFIXES; the route answers 404 for any other). */
export const PREVIEW_PREFIXES = ['advisor:cache_write_heavy:']
export const previewable = (a) => !!(a && typeof a.id === 'string' && PREVIEW_PREFIXES.some((p) => a.id.startsWith(p)))
/** The fixed set of the window dropdown (a select, not typing). */
export const PREVIEW_WINDOWS = [[7, 'Last 7 days'], [30, 'Last 30 days']]
export const previewUrl = (id) => `/api/actions/${encodeURIComponent(String(id))}/preview`
export const previewBody = (windowDays, scope) => ({ window_days: Number(windowDays) || 7, scope: scope || 'workspace' })

const num = (n) => Number(n || 0).toLocaleString('en-US')

/** "$70 to $110 per week" (a range, never one precise number); '' when the server gave no number. */
export function savesLine(p) {
  const s = p && p.saves
  if (!s) return ''
  const lo = money(s.low_usd_week)
  const hi = money(s.high_usd_week)
  return lo === hi ? `${hi} per week` : `${lo} to ${hi} per week`
}
/** "$92 per week": the server's midpoint, the headline above the range; '' when it gave none. */
export const savesMid = (p) => (p && p.saves && Number.isFinite(Number(p.saves.mid_usd_week)) && Number(p.saves.mid_usd_week) > 0 ? `${money(p.saves.mid_usd_week)} per week` : '')
/** "612 of 1,840 requests" (the replay count is shown, never hidden). */
export const changedLine = (p) => `${num(p && p.changed)} of ${num(p && p.replayed)} requests`
export const replayedLine = (p) => `Replayed ${num(p && p.replayed)} of ${num(p && p.requests_in_scope)} recorded requests`
export const rereadLine = (p) => (p && p.reread ? p.reread.note : 'Not measured')
export const qualityLine = (p) => (p && p.quality) || 'Not measured'
/** "72% sure" plus the server's reason. */
export function confidenceText(p) {
  const c = p && p.confidence
  return c ? { pct: Math.round(Number(c.value) * 100), level: c.level, reason: c.reason } : null
}
/** The headline of each edge state (the wireframe's board 4); the server's `next` line says what to do. */
export const STATE_HEADLINE = {
  not_enough_data: 'Not enough data', low_confidence: 'Low confidence', cannot_replay: 'Cannot be previewed: data not recorded',
  blocked: 'Blocked by a mandatory rule',
}
export const stateHeadline = (p) => STATE_HEADLINE[p && p.state] || ''
/** Per-day bars as percentages of the tallest day: grey = as it ran, green = with the change. */
export function dayBars(p) {
  const days = arr(p && p.per_day)
  const top = Math.max(0, ...days.map((d) => Number(d.before_usd) || 0))
  const pct = (v) => (top > 0 ? Math.max(1, Math.round(((Number(v) || 0) / top) * 100)) : 0)
  return days.map((d) => ({
    day: d.day, before: pct(d.before_usd), after: pct(d.after_usd),
    label: `${d.day}: ${money(d.before_usd)} as it ran, ${money(d.after_usd)} with the change, ${num(d.changed)} of ${num(d.requests)} requests changed`,
  }))
}
/** The fix button of a previewable action stays disabled until a preview ran AND the server's gate allows it. Returns '' when enabled. */
export function applyBlock(a, preview) {
  if (!previewable(a)) return ''
  if (!preview) return 'Run a preview first'
  return preview.apply && preview.apply.allowed ? '' : (preview.apply && preview.apply.reason) || 'This preview does not allow Apply'
}

// ---- Pilot, promote, apply, and "look at a request" (server: Rust state machine, docs/api/actions.md) --------------------------
// The server keeps the pilot (`a.pilot`: status, days left, the steps still allowed, a version) and decides every step. These helpers
// word it, build the requests and say why a button is off.
export const PILOT_DAYS = 7
const enc = (id) => encodeURIComponent(String(id))
export const pilotUrl = (id) => `/api/actions/${enc(id)}/pilot`
export const promoteUrl = (id) => `/api/actions/${enc(id)}/promote`
export const applyUrl = (id) => `/api/actions/${enc(id)}/apply`
export const exampleUrl = (id, windowDays, scope) => `/api/actions/${enc(id)}/example-request?window_days=${Number(windowDays) === 30 ? 30 : 7}&scope=${encodeURIComponent(scope || 'workspace')}`
const versioned = (a, body) => (a && a.pilot && Number.isInteger(a.pilot.version) ? { ...body, expected_version: a.pilot.version } : body)
export const pilotBody = (a, scope, days = PILOT_DAYS) => versioned(a, { scope: scope || 'workspace', days })
export const promoteBody = (a) => versioned(a, {})
export const applyBody = (a) => versioned(a, { scope: 'parent' })
/** "Pilot on Agent payments, 7 days" for the scope the person picked in the dropdown. */
export function pilotLabel(options, scope) {
  const o = arr(options).find((x) => x && x.value === scope)
  return `Pilot on ${(o && o.label) || 'this workspace'}, ${PILOT_DAYS} days`
}
const PARENT_WORDS = { user: 'your account', workspace: 'this workspace', department: 'this department', org: 'this organization' }
/** "Apply to all of this workspace": the parent level of the action (its `escalates_to`). */
export const applyAllLabel = (a) => `Apply to all of ${PARENT_WORDS[a && a.escalates_to] || 'this workspace'}`
const allowedSteps = (a) => arr(a && a.pilot && a.pilot.allowed)

/** The pilot line of a card: where the pilot is, in words. '' when none was ever started. */
export function pilotLine(a) {
  const p = (a && a.pilot) || {}
  switch (p.status) {
    case 'piloting': return `Pilot running on ${p.scope || 'workspace'}: ${p.days_left} ${p.days_left === 1 ? 'day' : 'days'} left`
    case 'pilot_complete': return `Pilot on ${p.scope || 'workspace'} finished (${p.days} days)`
    case 'promoted': return `Pilot promoted (${p.scope || 'workspace'})`
    case 'applied': return `Applied to ${String(p.applied_scope || '').replace(/^parent:/, 'all of the ') || 'the parent level'}`
    default: return ''
  }
}
/** The measured-against-range line; promote is true only when the server says the measure sits inside the range and a promote is open. */
export function verdictLine(a) {
  const v = a && a.range_verdict
  if (!v || !v.text) return null
  const promote = !!v.promote && allowedSteps(a).includes('promote')
  return { text: promote ? `${v.text} Within range, promote?` : v.text, promote }
}
/** Why each of the three buttons is off ('' = on). The preview must have run (and for Apply, its gate must allow it). */
export function pilotGates(a, preview) {
  const allowed = allowedSteps(a)
  const off = (step, why) => (allowed.includes(step) ? '' : why)
  const status = a && a.pilot && a.pilot.status
  const stepWhy = status === 'applied' ? 'Already applied' : status === 'piloting' ? 'A pilot is already running' : status === 'promoted' ? 'Already promoted' : 'Not available now'
  const needPreview = !preview ? 'Run a preview first' : preview.saves ? '' : (preview.next || 'This preview has no number')
  return {
    pilot: off('pilot', stepWhy) || needPreview,
    promote: off('promote', stepWhy),
    apply: off('apply', stepWhy) || applyBlock(a, preview) || (!preview ? 'Run a preview first' : ''),
  }
}
/** The example request in lines: sizes before and after, and what content is (not) here. */
export function exampleLines(ex) {
  if (!ex || !ex.before || !ex.after) return []
  return [
    `Before: ${num(ex.before.input_tokens)} input tokens, ${num(ex.before.tool_tokens)} of them tool results`,
    `After: ${num(ex.after.input_tokens)} input tokens, ${num(ex.after.tool_tokens)} of them tool results`,
    `The change removes ${num(ex.tokens_removed)} tokens from this request`,
    String((ex.content && ex.content.note) || ''),
  ].filter(Boolean)
}
