// Task readiness (plan 2026-11-08 B10, slice R5): the Runs chip, its filter, the run's per-version list, the evaluator
// spend line and the settings panel model. Pure helpers; the chip itself is decided by the server (Rust
// cc_rules::readiness::chip): this file only names and explains it. Honest wording: an async warning is a finding,
// never a stop, and a late one says the agent had already started.

export const CHIPS = ['ready', 'clarify', 'late', 'unavailable']
export const CHIP_LABEL = { ready: 'Ready', clarify: 'Clarify?', late: 'Late', unavailable: 'Unavailable' }
export const CHIP_TONE = {
  ready: 'border-emerald-400/40 text-emerald-300',
  clarify: 'border-amber-400/40 text-amber-300',
  late: 'border-orange-400/40 text-orange-300',
  unavailable: 'border-gray-500/40 text-gray-400',
}
export const SETTINGS_URL = '/api/settings/readiness'
export const MODES = ['off', 'local', 'warn', 'review']
export const MODE_LABEL = { off: 'Off', local: 'Local checks', warn: 'Warn (async)', review: 'Review before execution' }

const usd = (v) => (v == null ? null : v < 0.01 ? `$${Number(v).toFixed(4)}` : `$${Number(v).toFixed(2)}`)
const ms = (v) => (v == null ? null : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`)

/** The chip of a run row ({chip, verdict, status, cost_usd, latency_ms, wait_ms, version_seq}) or null when none. */
export function chipOf(readiness) {
  const c = readiness && readiness.chip
  return CHIPS.includes(c) ? c : null
}

/** The chip's tooltip: what it means, then the evaluator's cost, latency and the time the request was held. */
export function chipTitle(readiness) {
  const c = chipOf(readiness)
  if (!c) return ''
  const what = {
    ready: 'Readiness check: the instruction looked ready.',
    clarify: 'Readiness check: the instruction may need clarification. This is a finding, not a stop.',
    late: 'Readiness check: may need clarification, and the agent had already started before this result arrived.',
    unavailable: 'Readiness check: no assessment (evaluator unavailable, budget or privacy mode).',
  }[c]
  const v = readiness.version_seq > 1 ? ` Instruction version ${readiness.version_seq}.` : ''
  const parts = [usd(readiness.cost_usd) && `evaluator cost ${usd(readiness.cost_usd)}`,
    ms(readiness.latency_ms) && `latency ${ms(readiness.latency_ms)}`, `wait ${ms(readiness.wait_ms || 0)}`].filter(Boolean)
  return `${what}${v} ${parts.join(' · ')}`
}

/** Rows kept by the readiness filter ('' = all; 'none' = runs without a chip). */
export function filterByReadiness(runs, want) {
  if (!want) return runs
  return (runs || []).filter((r) => (want === 'none' ? !chipOf(r.readiness) : chipOf(r.readiness) === want))
}

const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`

/** What a row shows for its questions: the text for a content reader in Standard mode, else a clear state (the
 *  server never sends sealed markers or ciphertext as text). */
export function questionsText(r) {
  const n = Number(r && r.question_count) || 0
  const state = r && r.questions_state
  if (state === 'shown') {
    const qs = ((r && r.questions) || []).filter((q) => typeof q === 'string')
    return qs.length ? qs.join(' · ') : '-'
  }
  if (!n) return '-'
  if (state === 'sealed') return `${plural(n, 'question')} sealed (Sealed privacy mode)`
  if (state === 'encrypted') return `${plural(n, 'question')} encrypted, not shown here`
  return `${plural(n, 'question')} withheld (needs the content permission)`
}

/** Per-version rows of a run (GET /api/runs/{id}/quality `readiness`), newest first, for display. */
export function versionRows(list) {
  return (Array.isArray(list) ? list : []).map((r, i) => ({
    key: `${r.time || ''}-${i}`,
    version: r.version_seq == null ? '-' : `v${r.version_seq}`,
    mode: MODE_LABEL[r.mode] || r.mode || '-',
    status: r.status || '-',
    chip: CHIPS.includes(r.chip) ? r.chip : null,
    current: r.chip != null,
    verdict: r.verdict || '-',
    codes: (r.reason_codes || []).join(', '),
    questions: r.questions_state === 'shown' ? (r.questions || []).filter((q) => typeof q === 'string') : [],
    questionsState: r.questions_state || 'withheld',
    questionsText: questionsText(r),
    cost: usd(r.cost_usd) || '-',
    latency: ms(r.latency_ms) || '-',
    acted: r.agent_acted === true ? 'yes' : 'unknown',
    time: r.time || null,
  }))
}

/** The LLM spend panel's readiness line (GET /api/readiness/summary), or '' when nothing was assessed. Counts are
 *  assessments (one per instruction version), not runs. `filtered`: the panel's client filter is on (readiness rows
 *  carry no client, so the line is not filtered). */
export function spendLine(summary, { filtered = false } = {}) {
  const ev = summary && summary.evaluator
  const counts = (summary && summary.counts) || {}
  const total = CHIPS.reduce((s, c) => s + (counts[c] || 0), 0)
  if (!ev || (!total && !ev.calls)) return ''
  const flagged = (counts.clarify || 0) + (counts.late || 0)
  const tokens = (ev.input_tokens || 0) + (ev.output_tokens || 0)
  return `Readiness evaluator: ${ev.calls} call${ev.calls === 1 ? '' : 's'}, ${usd(ev.cost_usd || 0)}` +
    (tokens ? `, ${tokens.toLocaleString()} tokens` : '') + ` (not included in agent spend) · ${flagged} of ${total} assessments flagged` +
    (filtered ? ' · Not filtered by client' : '')
}

/** The settings panel model from GET /api/settings/readiness. */
export function settingsModel(view) {
  if (!view || !view.install) return null
  const min = view.install.minimum || 'off'
  const eff = view.effective || {}
  const alias = view.install.alias ? ` (configured as "${view.install.alias}")` : ''
  return {
    install: `${MODE_LABEL[view.install.mode] || view.install.mode}${alias}`,
    minimum: MODE_LABEL[min] || min,
    effective: MODE_LABEL[eff.mode] || eff.mode || '-',
    scope: eff.scope === 'minimum' ? 'raised to the admin minimum' : eff.scope === 'workspace' ? 'set for this workspace' : 'install default',
    choices: MODES.map((m) => ({ value: m, label: MODE_LABEL[m], disabled: MODES.indexOf(m) < MODES.indexOf(min) })),
    current: (view.override && view.override.mode) || '',
  }
}

/** The PUT body for a choice ('' = use the install default) or an error when the choice is below the minimum. */
export function settingsBody(choice, view) {
  const min = (view && view.install && view.install.minimum) || 'off'
  if (!choice) return { body: {} }
  if (!MODES.includes(choice)) return { error: 'Choose a readiness mode.' }
  if (MODES.indexOf(choice) < MODES.indexOf(min)) return { error: `The admin minimum is ${MODE_LABEL[min]}.` }
  return { body: { mode: choice } }
}
