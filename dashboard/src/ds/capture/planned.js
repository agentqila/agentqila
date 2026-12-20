// "Planned" elements: the console draws them, but the feature behind them is not built (a missing endpoint, engine or record), so no
// traffic or setting can ever fill them. A normal user must not meet them: they are hidden unless the viewer turns on "Show planned
// features" (Profile, Developer). The register itself stays complete for developers.
// A register entry is FILLABLE (stays visible, with user words from userWords.js) when its cost says none: the data exists or arrives with
// traffic, a setting or time. Everything else is planned. FILLABLE_EXTRA / PLANNED_EXTRA are the few that the cost text does not decide.
import { captureItem } from './registry.js'

export const SHOW_PLANNED_KEY = 'cc.show-planned'
const FILLABLE_EXTRA = ['compare.content', 'inc.detector', 'inc.expect-preview', 'connect-recent-unreachable', 'overview.overhead-trend', 'overview.anomalies-trend', 'overview.held-trend']   // a setting, a restart or time fills these
const PLANNED_EXTRA = ['ins.suggestion']

/** True when the register entry stands for something that is not built. An unregistered id is not hidden (it is a bug the register test catches). */
export function isPlanned(id) {
  const e = captureItem(id)
  if (!e) return false
  if (PLANNED_EXTRA.includes(id)) return true
  if (FILLABLE_EXTRA.includes(id)) return false
  return !/^none\b/i.test(e.cost || '')
}

const listeners = new Set()
let memory = false
const store = () => { try { return typeof localStorage !== 'undefined' ? localStorage : null } catch { return null } }

/** Is the "Show planned features" switch on? Default off. */
export function showPlanned() {
  try { const s = store(); const v = s && s.getItem(SHOW_PLANNED_KEY); return v === '1' ? true : v === '0' ? false : memory } catch { return memory }
}
export function setShowPlanned(on) {
  memory = !!on
  try { const s = store(); if (s) s.setItem(SHOW_PLANNED_KEY, on ? '1' : '0') } catch { /* blocked storage: the choice lasts for this page only */ }
  listeners.forEach((f) => f())
}
export function subscribePlanned(f) { listeners.add(f); return () => listeners.delete(f) }

/** Should the element of this register id be hidden right now? */
export const hiddenPlanned = (id) => isPlanned(id) && !showPlanned()
