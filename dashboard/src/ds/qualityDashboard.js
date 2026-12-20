// Quality > Dashboard (plan 2026-11-12-quality-dashboard): what is OBSERVED in real runs, from the reads the Results, Reliability
// and Checks tabs already make (same URLs, so the shared read cache serves both). Pure: no React, no fetch.
// Every tile carries one data-trust label: measured | estimated | partial | stale | unavailable.
import { sparkValues } from './series.js'
import { runtimeModel } from './evaluationView.js'
import { reliabilityModel } from './reliabilityView.js'
import { readState, judges } from './evalOverview.js'

export const TRUST = ['measured', 'estimated', 'partial', 'stale', 'unavailable']
export const TRUST_TEXT = { measured: 'Measured', estimated: 'Estimated', partial: 'Partial', stale: 'Stale', unavailable: 'Unavailable' }

/** Quality tab groups: what is observed in live traffic. Offline evaluation is its own page (pages/hubs/OfflineEvalHub.jsx). */
export const QUALITY_GROUPS = [
  { id: 'observed', label: 'Observed', tabs: ['dashboard', 'reliability', 'checks'] },
]
export const QUALITY_TAB_ORDER = QUALITY_GROUPS.flatMap((g) => g.tabs)
export const groupOf = (tab) => (QUALITY_GROUPS.find((g) => g.tabs.includes(tab)) || {}).label || ''

export const EMPTY_LINE = { text: 'No scored runs yet.', next: 'Turn on scoring in Checks', tab: 'checks' }
export const ERROR_LINE = { text: 'Could not read what is observed.', next: 'Open Reliability', tab: 'reliability' }

const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const mean = (a) => (a.length ? a.reduce((s, x) => s + x, 0) / a.length : null)

/** Change of the later half of a series against the earlier half; null without two points. */
export function periodDelta(series, key = 'value') {
  const v = sparkValues(series, key)
  if (v.length < 2) return null
  const h = Math.floor(v.length / 2)
  const prev = mean(v.slice(0, h))
  const cur = mean(v.slice(v.length - h))
  return fin(prev) && fin(cur) ? cur - prev : null
}

/** The trust of a read: unavailable (failed, nothing shown), stale (an older answer kept after a failed refresh), else `basis`. */
export function trustOf(load, basis = 'measured') {
  if (!load || (load.error && load.data == null)) return 'unavailable'
  if (load.refreshError) return 'stale'
  return basis
}

/** The visible trend words: the later half of the window against its earlier half (no separate previous-period read). */
export const HALVES = 'later half vs earlier half of the window'
export const deltaText = (d, fmt) => (d === null ? '' : d === 0 ? `flat, ${HALVES}` : `${d > 0 ? 'up' : 'down'} ${fmt(Math.abs(d))}, ${HALVES}`)
export const TREND_TIP = 'The change compares the mean of the later half of the chosen window with the mean of its earlier half; it is not a read of the previous window.'

/**
 * The tiles, from the loads {ev, al, tr, rel, err} ({data, error, refreshError}) and the overview read of the hub. Each tile:
 * {id, label, value, sub, trust, tab, trend ({values, higherIsBetter}) | undefined}.
 */
export function dashboardTiles({ ev, al, tr, rel, err, overview } = {}) {
  const m = runtimeModel(ev && ev.data, al && Array.isArray(al.data) ? al.data : undefined)
  const r = reliabilityModel(rel && rel.data)
  const out = []
  const evTrust = trustOf(ev)
  const scored = m && ev.data ? ev.data.scored || 0 : null
  out.push({ id: 'scored', label: 'Scored calls', tab: 'dashboard', trust: evTrust,
    tip: 'LLM calls in the window that received a score, out of all calls.',
    value: scored === null ? 'unavailable' : scored.toLocaleString('en-US'),
    sub: m ? m.coverage : 'the evaluation read failed', trend: { values: sparkValues(tr && tr.data, 'n'), higherIsBetter: true } })
  // Scores are estimates (CBE rules or a judge); a partly scored window is partial.
  const scoreTrust = evTrust !== 'measured' ? evTrust : m && m.unscored > 0 ? 'partial' : 'estimated'
  const d = periodDelta(tr && tr.data)
  out.push({ id: 'score', label: 'Average score', tab: 'dashboard', tip: `Mean score of the scored calls (estimates). ${TREND_TIP}`, trust: m && m.avg === null && evTrust === 'measured' ? 'unavailable' : scoreTrust,
    value: m && m.avg !== null ? `${Math.round(m.avg * 100)} / 100` : 'needs data',
    sub: deltaText(d, (x) => `${Math.round(x * 100)} pts`) || (m && m.avg === null ? 'nothing scored in this range' : 'mean of scored calls'),
    trend: { values: sparkValues(tr && tr.data), higherIsBetter: true } })
  const relTrust = trustOf(rel)
  const ed = periodDelta(err && err.data)
  out.push({ id: 'failures', label: 'Request failure rate', tab: 'reliability', tip: `Forwarded requests that failed (HTTP 400 or above, or unreachable), out of all forwarded requests. ${TREND_TIP}`, trust: r && r.empty && relTrust === 'measured' ? 'unavailable' : relTrust,
    value: r && r.errorPct !== null ? `${r.errorPct}%` : r ? 'needs data' : 'unavailable',
    sub: deltaText(ed, (x) => `${x.toFixed(1)} pts`) || (r ? (r.empty ? 'no forwarded requests' : `${r.failed.toLocaleString('en-US')} of ${r.requests.toLocaleString('en-US')} requests failed`) : 'the reliability read failed'),
    trend: { values: sparkValues(err && err.data), higherIsBetter: false } })
  const alTrust = trustOf(al)
  const alerts = m && m.driftAgents !== null ? m.drift.length : null
  out.push({ id: 'drift', label: 'Drift alerts', tab: 'checks', trust: alerts === null ? 'unavailable' : alTrust,
    tip: 'Count of drift alerts (an agent with its recent average below its own baseline), up to the 20 most recent. It is the only flagged signal the existing Quality tabs load; it does not count failing checks.',
    value: alerts === null ? 'unavailable' : `${alerts} alert${alerts === 1 ? '' : 's'}`, sub: alerts === null ? 'drift alerts not read' : alerts ? `on ${m.driftAgents} agent${m.driftAgents === 1 ? '' : 's'}` : 'none in this range' })
  const st = readState(overview)
  let cal = { value: 'unavailable', sub: st === 'off' ? 'needs the database' : 'calibration not read', trust: 'unavailable' }
  if (st === 'loading') cal = { value: '…', sub: 'reading', trust: 'partial' }
  if (st === 'ready') {
    const js = judges(overview.data)
    const ok = js.filter((j) => j.status === 'judge_ok').length
    cal = js.length
      ? { value: `${ok} of ${js.length}`, sub: ok === js.length ? 'judges calibrated' : 'judges need labels or review', trust: ok === js.length ? 'measured' : 'partial' }
      : { value: 'none', sub: 'no judge has scored yet', trust: 'unavailable' }
  }
  out.push({ id: 'calibration', label: 'Judges calibrated', tab: 'checks', tip: 'Judge, rubric and version groups whose agreement with human labels meets the bar, out of all groups that scored.', ...cal })
  return out
}

/** loading | error (every observed read failed) | empty (nothing scored and nothing forwarded) | ready */
export function dashboardState({ ev, rel } = {}) {
  if ((!ev || ev.loading) && (!rel || rel.loading)) return 'loading'
  const evOk = ev && ev.data != null
  const relOk = rel && rel.data != null
  if (!evOk && !relOk) return 'error'
  const m = runtimeModel(evOk ? ev.data : null)
  const r = reliabilityModel(relOk ? rel.data : null)
  if ((!m || m.empty) && (!r || r.empty)) return 'empty'
  return 'ready'
}
