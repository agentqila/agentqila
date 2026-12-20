// Run ETA: turns the server's estimate (GET /api/runs/{id}/eta, GET /api/eta/live; computed by the Rust model in
// cc-analytics) into the words a page shows. No arithmetic about the estimate itself lives here: the server sends the
// state, the figures and the track record; this file only formats them. See docs/superpowers/plans/2026-11-05-run-eta-and-incidents.md.

export const RUN_POLL_MS = 15000   // while a run page is open
export const LIST_POLL_MS = 30000  // lists and the Overview

const REASONS = {
  disabled: 'The run estimate is switched off on this install (CC_ETA).',
  no_database: 'There is no database to read run history from.',
  unsupported_core: 'This install\'s core is older than the dashboard and cannot compute estimates. Rebuild or update it.',
  no_requests: 'This run has no recorded requests yet.',
  error: 'The estimate could not be computed just now. The elapsed time is still shown.',
}

/** The reason text of an unavailable estimate. */
export const unavailableReason = (reason) => REASONS[reason] || REASONS.error

const finite = (x) => typeof x === 'number' && Number.isFinite(x)

/** Exact elapsed time: 4m 10s, 1h 05m. */
export function fmtClock(s) {
  if (!finite(s) || s < 0) return '-'
  const t = Math.round(s)
  if (t < 60) return `${t}s`
  if (t < 3600) return `${Math.floor(t / 60)}m ${String(t % 60).padStart(2, '0')}s`
  return `${Math.floor(t / 3600)}h ${String(Math.floor((t % 3600) / 60)).padStart(2, '0')}m`
}

// A rounded span as {n, unit}: under a minute, minutes, hours, days.
function parts(s) {
  const t = Math.max(0, s)
  if (t < 60) return { n: null, unit: '', text: '<1 min' }
  if (t < 5400) return { n: Math.round(t / 60), unit: 'min', text: `${Math.round(t / 60)} min` }
  if (t < 172800) { const h = Math.round(t / 360) / 10; return { n: h, unit: 'h', text: `${h} h` } }
  const d = Math.round(t / 8640) / 10
  return { n: d, unit: 'd', text: `${d} d` }
}

/** About how long: "<1 min", "11 min", "2.5 h". */
export const fmtApprox = (s) => (finite(s) ? parts(s).text : '-')

/** A range with one unit when both ends share it: "4-17 min". */
export function fmtRange(lo, hi) {
  if (!finite(lo) || !finite(hi)) return ''
  const a = parts(lo), b = parts(hi)
  if (a.unit && a.unit === b.unit) return `${a.n}-${b.n} ${a.unit}`
  return `${a.text}-${b.text}`
}

/** Clock time of a Unix-seconds instant, 24 h, local: 14:02. */
export function fmtAt(unixSeconds) {
  if (!finite(unixSeconds) || unixSeconds <= 0) return '-'
  return new Date(unixSeconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
}

/** The track-record sentence for an estimate, or ''. */
export function recordText(e) {
  const r = e && e.track_record
  if (!r || !r.of) return e && e.state === 'estimate' ? 'Not enough past checks of this kind yet to say how often it is right.' : ''
  const base = `Right ${r.right} of ${r.of} past checks`
  return e.interval_shown ? `${base} on recent runs.` : `${base}: outside the 75-85% we require, so no range is shown.`
}

/** An estimate's comparison group is too spread to give a figure when its 80% range is wider than this ratio (p90/p10). */
export const WIDE_SPREAD = 5

/**
 * How far an estimate's figure can be trusted (running-now-v3): { ratio, wide, mixed, verdict }.
 *  - wide: the group's p90/p10 > WIDE_SPREAD (or p10 is 0 while p90 is not);
 *  - mixed: the answering group is coarser than the run's own kind (the run has an agent type, the group level is under 3);
 *  - verdict: 'suppress' (wide or mixed: no figure), 'rough' (no calibrated range, so the spread is unknown), 'ok'.
 * The server's `spread` (python run_eta.spread_of, the same rule) wins when it is sent.
 */
export function spreadOf(e) {
  if (!e || typeof e !== 'object') return { ratio: null, wide: false, mixed: false, verdict: 'rough' }
  const s = e.spread
  if (s && typeof s === 'object' && ['ok', 'rough', 'suppress'].includes(s.verdict)) return { ratio: finite(s.ratio) ? s.ratio : null, wide: !!s.wide, mixed: !!s.mixed, verdict: s.verdict }
  const known = finite(e.p10_s) && finite(e.p90_s) && e.p90_s >= 0
  const ratio = known && e.p10_s > 0 ? e.p90_s / e.p10_s : null
  const wide = known && (ratio == null ? e.p90_s > 0 : ratio > WIDE_SPREAD)
  const mixed = !!e.agent_type && finite(e.group_level) && e.group_level < 3
  return { ratio, wide, mixed, verdict: wide || mixed ? 'suppress' : known ? 'ok' : 'rough' }
}

const SUPPRESS_DETAIL = (sp, basis) => `${sp.mixed ? 'The similar runs on record are of mixed kinds' : `Similar runs took very different times (the slowest tenth over ${WIDE_SPREAD}x the fastest)`}, so no figure is shown. ${basis}`

const CONF = { high: 'High confidence', medium: 'Medium confidence', low: 'Low confidence' }

/**
 * What to show for one estimate, or null when nothing should show (no estimate, or a run silent so long it is not live).
 * { state, tone, label, detail, basis, record, confidence, noData }
 *  state: estimate | maybe_waiting | waiting | waiting_on_subagent | not_enough_history | unavailable
 *  tone: ok | warn | muted
 *  label: the one-line chip text; detail: the full sentence; noData: capture-register id for a state with no figure.
 */
export function etaModel(e) {
  if (!e || typeof e !== 'object') return null
  if (e.state === 'inactive' || e.activity === 'inactive') return null
  const elapsed = finite(e.elapsed_active_s) ? fmtClock(e.elapsed_active_s) : ''
  const running = elapsed ? `Running ${elapsed} active.` : ''
  const basis = e.group && e.n ? `Based on ${e.n} similar runs (${e.group}).` : ''
  const conf = e.confidence ? CONF[e.confidence] || '' : ''
  const record = recordText(e)
  const child = finite(e.longest_child_s) ? ` Longest sub-agent: about ${fmtApprox(e.longest_child_s)} left.` : ''
  switch (e.state) {
    case 'unavailable':
      return { state: e.state, tone: 'muted', label: 'Estimate unavailable', detail: unavailableReason(e.reason), basis: '', record: '', confidence: '', noData: 'eta-unavailable' }
    case 'not_enough_history': {
      const past = e.reason === 'past_history'
      return {
        state: e.state, tone: 'muted', noData: 'eta-history', confidence: '', record: '', basis: '',
        label: past ? 'Longer than any similar run' : `Not enough history (${e.n || 0} of ${e.min_n || 30})`,
        detail: `${running} ${past
          ? `This run has been going longer than all ${e.n || 0} similar runs on record, so there is nothing to compare it with.`
          : `Only ${e.n || 0} finished ${e.n === 1 ? 'run' : 'runs'} of this kind ${e.n === 1 ? 'is' : 'are'} on record; an estimate needs ${e.min_n || 30}. Main sessions have no natural end and get no estimate.`}`.trim(),
      }
    }
    case 'waiting': {   // silence only: nothing observed that it waits on, so it is not called waiting (running-now-v3)
      const since = fmtAt(e.last_activity)
      return { state: e.state, tone: 'muted', label: `No activity since ${since}`, noData: null, confidence: '', basis: '', record: '',
        detail: `${running} No tool or model call for ${fmtClock(e.idle_s)} (since ${since}) and nothing observed that it is waiting on; an agent that finished its turn looks like this. No countdown.`.trim() }
    }
    case 'waiting_on_subagent':
      return { state: e.state, tone: 'warn', label: 'Waiting on sub-agent', noData: null, confidence: '', basis: '', record: '',
        detail: `${running} Silent for ${fmtClock(e.idle_s)}, but a sub-agent is still working.${child}`.trim() }
    case 'maybe_waiting': {
      const sp = spreadOf(e)
      if (sp.verdict === 'suppress') return { state: e.state, tone: 'warn', label: 'Maybe waiting', noData: null, confidence: '', basis, record: '', detail: `${running} Silent for ${fmtClock(e.idle_s)}. ${SUPPRESS_DETAIL(sp, basis)}`.trim() }
      const left = finite(e.p50_s) ? `~${fmtApprox(e.p50_s)} left, paused` : 'no countdown'
      return { state: e.state, tone: 'warn', label: `Maybe waiting · ${left}`, noData: null, confidence: conf, basis, record,
        detail: `${running} Silent for ${fmtClock(e.idle_s)}: it may be waiting for a person. The countdown is frozen at about ${finite(e.p50_s) ? fmtApprox(e.p50_s) : 'its last value'} and resumes if work continues. ${basis}`.trim() }
    }
    case 'estimate': {
      const sp = spreadOf(e)
      if (sp.verdict === 'suppress') {
        return { state: e.state, tone: 'muted', noData: null, confidence: '', basis, record: '', spread: sp.verdict,
          label: `No reliable estimate (${sp.mixed ? 'mixed kinds' : 'wide spread'})`, detail: `${running} ${SUPPRESS_DETAIL(sp, basis)}`.replace(/\s+/g, ' ').trim() }
      }
      if (sp.verdict === 'rough') {
        const m = fmtApprox(e.p50_s)
        return { state: e.state, tone: 'muted', noData: null, confidence: CONF.low, basis, record, spread: sp.verdict,
          label: `Rough: ~${m} left?`, detail: `${running} Rough: about ${m} more, but the spread of similar runs is not known (no calibrated range), so this can be far off.${child} ${basis}`.replace(/\s+/g, ' ').trim() }
      }
      const mid = fmtApprox(e.p50_s)
      const range = e.interval_shown && finite(e.p10_s) && finite(e.p90_s) ? fmtRange(e.p10_s, e.p90_s) : ''
      return { state: e.state, tone: 'ok', noData: null, confidence: conf, basis, record,
        label: range ? `~${mid} left (${range})` : `~${mid} left`,
        detail: `${running} Likely about ${mid} more${range ? ` (80% range ${range})` : ''}.${child} ${basis}`.replace(/\s+/g, ' ').trim() }
    }
    default:
      return null
  }
}

/** { run_id: estimate } of a live-list answer. */
export function etaByRun(live) {
  const out = {}
  for (const e of (live && Array.isArray(live.runs) ? live.runs : [])) if (e && e.run_id) out[e.run_id] = e
  return out
}

/** The Overview's "running now" line: how many runs, split by what they are doing. '' when none. */
export function liveSummary(live) {
  const runs = live && Array.isArray(live.runs) ? live.runs : []
  if (!runs.length) return ''
  const by = { computing: 0, maybe_waiting: 0, waiting: 0 }
  for (const e of runs) if (by[e.activity] !== undefined) by[e.activity] += 1
  const bits = []
  if (by.computing) bits.push(`${by.computing} computing`)
  if (by.maybe_waiting) bits.push(`${by.maybe_waiting} maybe waiting`)
  if (by.waiting) bits.push(`${by.waiting} waiting`)
  return `${runs.length} ${runs.length === 1 ? 'run' : 'runs'} active: ${bits.join(', ')}`
}

/** The text behind the (i): what the estimate is, what the range and the track record mean. */
export const ETA_TIP = [
  'An estimate of how much longer this run will keep working, from how long similar finished runs took after the same amount of work.',
  'Time counts only while the agent is working: a pause of over five minutes is a person thinking or waiting, so it is not counted and no countdown is shown during it.',
  'The range is meant to contain the true remaining time 8 times in 10. The track record ("right N of M") is how often it did on recent runs the model had not seen; a range that did not hold well enough is hidden.',
  'With too few similar runs on record there is no estimate. Durations and counts only; no content is read.',
].join(' ')
