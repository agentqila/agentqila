// Run header: Active / Finished state and the Debug drawer's visibility. Pure helpers.
export const ACTIVE_WINDOW_MS = 5 * 60 * 1000
export const PROBE_MS = 10000

/** {state: 'active'|'finished', label, reason}. A run is active when its last request is within 5 minutes or the proxy is
    holding one of its requests. `lastActivity` is an ISO time (the run's last request / end); unknown -> finished. */
export function runActivity({ lastActivity, held = 0, now = Date.now() } = {}) {
  if (held > 0) return { state: 'active', label: 'Active', reason: `${held} request${held === 1 ? '' : 's'} held by debug` }
  const t = Date.parse(lastActivity || '')
  if (!isNaN(t) && now - t <= ACTIVE_WINDOW_MS && now - t >= -ACTIVE_WINDOW_MS) return { state: 'active', label: 'Active', reason: 'request in the last 5 minutes' }
  return { state: 'finished', label: 'Finished', reason: 'no request in the last 5 minutes' }
}

/** What the header shows for the debug probe result ('off' 404, 'denied' 401/403, 'unavailable', 'ok') and activity.
    -> {show: 'none'|'denied'|'button', button: 'Debug'|'Debug history'|''}. */
export function debugControl(probe, activity) {
  if (probe === 'off' || probe === 'unavailable' || probe === null || probe === undefined) return { show: 'none', button: '' }
  if (probe === 'denied') return { show: 'denied', button: '' }
  return { show: 'button', button: activity.state === 'active' ? 'Debug' : 'Debug history' }
}

export const FINISHED_NOTE = 'Run finished, nothing to pause.'
export const NO_HISTORY_NOTE = 'No history recorded: past holds are not stored.'

export const FINISHED_RULE = 'Controls exist only while a run is active. A finished run cannot be paused.'
export const WHERE_DEBUG_LIVES = 'Where Debug lives: one button in the Run header opens a drawer for this run. A badge on Runs and on the Guard strip says how many requests wait. A global Debug page, admin only, lists all of them. When debug mode is off, none of this is shown.'

/** "2 min ago" / "3 h ago" / "just now" from an ISO time; '' when unknown. */
export function agoText(iso, now = Date.now()) {
  const t = Date.parse(iso || '')
  if (isNaN(t)) return ''
  const s = Math.max(0, Math.round((now - t) / 1000))
  if (s < 45) return 'just now'
  const m = Math.round(s / 60)
  if (m < 60) return `${m} min ago`
  const h = Math.round(m / 60)
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`
}

/** The state line next to the badge: "Active · last request 2 min ago" or "Finished · Oct 31, 04:12 AM · ran 81 h".
    `fmtWhen` and `fmtDuration` come from runsShared (passed in to keep this file import-free). */
export function activityLine(run, activity, { fmtWhen, fmtDuration, now = Date.now() }) {
  const r = run || {}
  if (activity.state === 'active') {
    const ago = agoText(r.ended_at, now)
    return `Active${ago ? ` · last request ${ago}` : ''}`
  }
  const parts = ['Finished']
  if (r.ended_at) parts.push(fmtWhen(r.ended_at))
  if (Number(r.duration_s) > 0) parts.push(`ran ${fmtDuration(r.duration_s)}`)
  return parts.join(' · ')
}
