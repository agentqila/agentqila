// Replay with another model: pure helpers (no React, no fetch). Replay sends the recorded model requests of a run to
// another model with the recorded tool results frozen. The replay engine does not exist yet, so this file only
// decides (1) whether stored content allows a replay, (2) the setup choices, (3) the recorded (A) side from the
// run's /requests rows. Nothing here invents a B-side value.
import { fmtMoney as money } from './format.js'
import { num } from '../components/traceShared.js'

export const REPLAY_NOT_BUILT = 'Replay is not available: the replay engine is not built yet'
export const REPLAY_PRIVILEGE = 'Running a replay needs the read privilege on content (admin or operator) and spends against the namespace budget.'
export const PROMOTE_NOTE = 'Promote does not switch anything. It writes a suggestion, for example "route summary turns to <model>" or "use compression level O2 for this agent", for the owner to review under Change log. Needs the manage privilege to apply.'

export const LEVEL_CHOICES = [
  { id: 'rec', label: 'As recorded' }, { id: 'O1', label: 'O1' }, { id: 'O2', label: 'O2' }, { id: 'O3', label: 'O3' },
]
export const RULESET_CHOICES = [
  { id: 'rec', label: 'As recorded (revision not recorded)' }, { id: 'cur', label: 'Current rule set' },
]
export const SCOPE_CHOICES = [
  { id: 'turn', label: 'This turn' }, { id: 'sel', label: 'Selected turns' }, { id: 'run', label: 'Whole run' },
]
export const CAP_CHOICES = [5, 20, 50]

/** Roles that hold the `content` permission (server auth.Role: admin and operator). */
export const canReadContent = (role) => role === 'admin' || role === 'operator'

/** The replay gate from GET /api/content-storage (`st`, null while loading) and the user's role.
 *  -> {state: 'loading'|'stored'|'none'|'unknown'|'forbidden', ok, title, reason, note}
 *  Encrypted-without-key and Sealed modes are not built yet (settings Content privacy lists them as Planned), so they
 *  cannot be detected: the wording says so instead of guessing. */
export function contentGate(st, role, error = '') {
  if (error) return { state: 'unknown', ok: false, title: 'Replay needs stored content', reason: `Content storage could not be read (${error}).`, note: '' }
  if (st === null || st === undefined) return { state: 'loading', ok: false, title: 'Checking stored content', reason: '', note: '' }
  const rec = st && typeof st.recording === 'object' && st.recording ? st.recording : null
  if (!rec) return { state: 'unknown', ok: false, title: 'Replay needs stored content', reason: 'The proxy did not report whether it stores content (not running, or an older version), so there is nothing to confirm a replay can read.', note: '' }
  if (!rec.store_content) return { state: 'none', ok: false, title: 'Replay needs stored content', reason: 'Content is not stored (Standard mode without retention, or Sealed mode), so there are no recorded requests to send. Metadata alone cannot be replayed.', note: '' }
  // rows is only a real count once the background count has finished (counts_state fresh/stale, or an older server)
  if (num(st.rows) === 0 && !['computing', 'unavailable'].includes(st.counts_state)) return { state: 'none', ok: false, title: 'Replay needs stored content', reason: 'Content storage is on but no text has been stored yet, so there are no recorded requests to send.', note: '' }
  if (!canReadContent(role)) return { state: 'forbidden', ok: false, title: 'Replay needs stored content', reason: 'Your role cannot view stored text. Ask an admin or an operator.', note: '' }
  const prot = rec.content_protection || 'redacted'
  const keyNote = prot === 'tokenized' ? (st.vault_key === false ? 'PII is stored as vault tokens and the vault key is not set, so tokens cannot be restored for a replay.' : 'PII is stored as vault tokens; they are restored in the proxy only.') : ''
  return { state: 'stored', ok: true, title: 'Stored content', reason: '', note: `Stored ${prot}, never raw.${keyNote ? ` ${keyNote}` : ''}` }
}

/** "3, 5, 7" or "3-5" -> sorted unique turn numbers that exist in `available` (numbers). */
export function parseTurns(text, available = []) {
  const have = new Set(available.map(Number))
  const out = new Set()
  for (const part of String(text || '').split(/[\s,]+/).filter(Boolean)) {
    const m = /^(\d{1,7})(?:-(\d{1,7}))?$/.exec(part)
    if (!m) continue
    const a = Number(m[1])
    const b = m[2] ? Number(m[2]) : a
    const lo = Math.min(a, b)
    const hi = Math.min(Math.max(a, b), lo + 5000)
    for (let t = lo; t <= hi; t++) if (have.has(t)) out.add(t)
  }
  return [...out].sort((x, y) => x - y)
}

/** Distinct turn numbers (> 0) of the requests, ascending. */
export function turnsOf(requests) {
  return [...new Set((requests || []).map((r) => num(r.turn_seq)).filter((t) => t > 0))].sort((a, b) => a - b)
}

/** The turns a scope covers: 'turn' -> [turn] (the ?turn= value, else the latest turn), 'sel' -> the parsed list, 'run' -> all. */
export function scopeTurns(scope, { turn, selectedText, all }) {
  const list = (all || []).map(Number)
  if (scope === 'run') return list
  if (scope === 'sel') return parseTurns(selectedText, list)
  const t = Number(turn)
  if (Number.isFinite(t) && t > 0 && list.includes(t)) return [t]
  return list.length ? [list[list.length - 1]] : []
}

/** Words for the scope line: "turn 3", "3 selected turns (3, 5, 7)", "the whole run (111 turns)". */
export function scopeText(scope, turns, allCount) {
  if (scope === 'run') return `the whole run (${allCount} ${allCount === 1 ? 'turn' : 'turns'})`
  if (scope === 'sel') return turns.length ? `${turns.length} selected ${turns.length === 1 ? 'turn' : 'turns'} (${turns.join(', ')})` : 'no turns selected'
  return turns.length ? `turn ${turns[0]}` : 'no turn'
}

export function percentile(values, p) {
  const v = values.filter((x) => Number.isFinite(x)).sort((a, b) => a - b)
  if (!v.length) return null
  const i = (v.length - 1) * p
  const lo = Math.floor(i)
  const hi = Math.ceil(i)
  return v[lo] + (v[hi] - v[lo]) * (i - lo)
}

/** The recorded (A) measures of the requests of the chosen turns. Latency is null when no row carries one. */
export function recordedMeasures(requests, turns) {
  const want = new Set(turns)
  const rows = (requests || []).filter((r) => want.has(num(r.turn_seq)))
  const lat = rows.map((r) => (r.latency_ms === null || r.latency_ms === undefined ? NaN : Number(r.latency_ms)))
  return {
    requests: rows.length,
    costUsd: rows.reduce((s, r) => s + num(r.cost_usd), 0),
    unpriced: rows.filter((r) => r.has_usage && r.priced === false).length,
    inTokens: rows.reduce((s, r) => s + num(r.input_tokens) + num(r.cache_read_tokens) + num(r.cache_write_tokens), 0),
    outTokens: rows.reduce((s, r) => s + num(r.output_tokens), 0),
    warned: rows.filter((r) => r.warned).length,
    blocked: rows.filter((r) => r.blocked).length,
    latency: lat.some(Number.isFinite) ? { p50: percentile(lat, 0.5), p95: percentile(lat, 0.95), p99: percentile(lat, 0.99), known: lat.filter(Number.isFinite).length } : null,
  }
}

/** One row per turn for the 'Per turn' list: recorded side only. */
export function recordedPerTurn(requests, turns) {
  return turns.map((t) => {
    const m = recordedMeasures(requests, [t])
    return { turn: t, requests: m.requests, costUsd: m.costUsd, outTokens: m.outTokens, latency: m.latency }
  })
}

/** Distinct models the requests used with call counts, most used first. */
export function modelsSeen(requests) {
  const c = new Map()
  for (const r of requests || []) { const m = String(r.model || ''); if (m) c.set(m, (c.get(m) || 0) + 1) }
  return [...c.entries()].sort((a, b) => b[1] - a[1]).map(([model, calls]) => ({ model, calls }))
}

const sec = (ms) => (ms === null || ms === undefined ? '?' : (ms / 1000).toFixed(1))
export const fmtLatency = (l) => (l ? `${sec(l.p50)} / ${sec(l.p95)} / ${sec(l.p99)} s` : null)
const n0 = (v) => Math.round(num(v)).toLocaleString('en-US')
export const fmtMoney = (v) => money(num(v))

/** The rows of the A-against-B table. `a` is recordedMeasures(); B is never filled (no replay engine).
 *  -> [{key, label, a: string|null, aId: capture id when A is not recorded, bId: capture id of the missing B cell}] */
export function measureRows(a) {
  return [
    { key: 'det', label: 'Score, deterministic', a: null, aId: 'replay-scores', bId: 'replay-b-measures' },
    { key: 'judge', label: 'Score, judge (estimate)', a: null, aId: 'replay-scores', bId: 'replay-b-measures' },
    { key: 'cost', label: 'Cost', a: a.requests ? fmtMoney(a.costUsd) + (a.unpriced ? ' (some calls unpriced)' : '') : null, aId: 'replay-recorded', bId: 'replay-b-measures' },
    { key: 'lat', label: 'Latency P50 / P95 / P99', a: fmtLatency(a.latency), aId: 'replay-latency-a', bId: 'replay-b-measures' },
    { key: 'tok', label: 'Tokens in / out', a: a.requests ? `${n0(a.inTokens)} / ${n0(a.outTokens)}` : null, aId: 'replay-recorded', bId: 'replay-b-measures' },
    { key: 'guard', label: 'Guard verdicts', a: a.requests ? `${a.warned} warn, ${a.blocked} block` : null, aId: 'replay-recorded', bId: 'replay-b-measures' },
  ]
}

/** Why the Replay button is disabled, in order of what to fix first. */
export function replayBlockedReason(gate, turns) {
  if (!gate.ok) return gate.state === 'loading' ? 'Checking stored content' : gate.reason
  if (!turns.length) return 'Pick at least one turn that exists in this run'
  return REPLAY_NOT_BUILT
}

/** Confirm-step sentence; the estimate is null while there is no price per model. */
export function confirmText(estimate, modelName) {
  return `This will spend about ${estimate === null || estimate === undefined ? '(an estimate needs a price per model, not available)' : fmtMoney(estimate)} on ${modelName || 'the chosen model'}. Tools are not run.`
}
