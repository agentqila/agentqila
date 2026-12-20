/* What one listed run is doing, from facts only (pure, no React; running-now-v3). Shared by the Running now list and its Quiet
   runs strip so the two never disagree: ONE threshold (the Quiet runs default, 5 min) and ONE rule.
   - waiting: only an observed wait, with its cause (today: the estimator saw a sub-agent still working).
   - in a tool: silent past the threshold but a tool span is open (activity in flight).
   - idle: silent past the threshold, no tool in flight and nothing observed it waits on (a finished turn looks like this).
   - no activity: silent past the threshold and the data cannot say whether a tool is in flight.
   - otherwise the estimator's own words (computing, maybe waiting).
   idle and no activity are the quiet runs. This is display only: the stuck alerts keep their own thresholds. */

import { DEFAULT_MINUTES, quietText } from './staleAgents.js'

export { quietText }
import { durText } from './runningTree.js'

export const QUIET_MIN = DEFAULT_MINUTES
export const QUIET_MS = QUIET_MIN * 60000
export const IDLE_TIP = 'No tool or model call in flight and nothing observed it is waiting on; an agent that finished its turn looks like this.'
export const NO_ACTIVITY_TIP = 'No tool or model call recorded since then; whether a tool is still in flight is not known here.'
export const SINCE_TIP = 'Time since the run started, including idle gaps between turns.'
export const ACTIVE_TIP = 'Active time: the sum of the gaps of up to 5 minutes between its model calls (the run estimate\'s fold of request times).'

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const hhmm = ms => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
const WORDS = { estimate: 'computing', computing: 'computing', maybe_waiting: 'maybe waiting' }

/** { key, tone ('ok' | 'warn' | 'muted' | 'busy'), since ('' or 'idle since HH:MM'), tip, cause, quiet }. */
export function activityOf(item, nowMs) {
  const x = item || {}
  const e = x.eta || {}
  if (e.state === 'waiting_on_subagent') return { key: 'waiting', tone: 'warn', since: '', tip: 'Silent itself while a sub-agent is still working.', cause: 'on a sub-agent', quiet: false }
  const silent = isNum(x.lastMs) && isNum(nowMs) && nowMs - x.lastMs >= QUIET_MS
  if (silent) {
    if (x.tool) return { key: 'in a tool', tone: 'busy', since: '', tip: `${x.tool} is still in flight (an open tool span).`, cause: '', quiet: false }
    if (x.tool === null) return { key: 'idle', tone: 'muted', since: `idle since ${hhmm(x.lastMs)}`, tip: IDLE_TIP, cause: '', quiet: true }
    return { key: 'no activity', tone: 'muted', since: `no activity since ${hhmm(x.lastMs)}`, tip: NO_ACTIVITY_TIP, cause: '', quiet: true }
  }
  const key = WORDS[e.state] || WORDS[x.activity] || 'active'
  return { key, tone: key === 'maybe waiting' ? 'warn' : 'ok', since: '', tip: '', cause: '', quiet: false }
}

/** The quiet runs of a list: exactly its idle / no-activity rows. */
export const quietItems = (items, nowMs) => (Array.isArray(items) ? items : []).filter(i => activityOf(i, nowMs).quiet)

/** { since, active }: time since the start (wall time incl. idle gaps) and the active time when the estimator computed it. */
export function timeOf(item, nowMs) {
  const x = item || {}
  const since = isNum(x.startedMs) && isNum(nowMs) ? durText(nowMs - x.startedMs) : durText(null)
  const a = x.eta && x.eta.elapsed_active_s
  return { since, active: isNum(a) && a >= 0 ? durText(a * 1000) : null }
}
