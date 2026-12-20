// Pure rules for the draggable sidebar width: limits, keyboard steps, clamping, and the saved value. No DOM here.
export const SIDEBAR_MIN = 220
export const SIDEBAR_MAX = 480
export const SIDEBAR_STEP = 16
export const SIDEBAR_KEY = 'cc.sidebar-width'

export function clampWidth(w, max = SIDEBAR_MAX, min = SIDEBAR_MIN) {
  const n = Number(w)
  if (!Number.isFinite(n)) return min
  return Math.min(Math.max(Math.round(n), min), Math.max(min, max))
}

/* The largest width that still leaves room for the page: never more than the max, never wider than 60% of the window. */
export function maxFor(viewport) {
  const v = Number(viewport)
  if (!Number.isFinite(v) || v <= 0) return SIDEBAR_MAX
  return Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, Math.floor(v * 0.6)))
}

/* The width after a key; null when the key is not one the handle uses. */
export function widthAfterKey(width, key, max = SIDEBAR_MAX) {
  if (key === 'ArrowLeft') return clampWidth(width - SIDEBAR_STEP, max)
  if (key === 'ArrowRight') return clampWidth(width + SIDEBAR_STEP, max)
  if (key === 'Home') return SIDEBAR_MIN
  if (key === 'End') return clampWidth(max, max)
  return null
}

/* A saved value back into a width, else the default. */
export function parseSaved(raw, dflt, max = SIDEBAR_MAX) {
  if (raw == null || raw === '') return clampWidth(dflt, max)
  const n = Number(raw)
  return Number.isFinite(n) ? clampWidth(n, max) : clampWidth(dflt, max)
}

export function readSaved(dflt, max) {
  try { return parseSaved(window.localStorage.getItem(SIDEBAR_KEY), dflt, max) } catch { return clampWidth(dflt, max) }
}
export function writeSaved(w) {
  try { window.localStorage.setItem(SIDEBAR_KEY, String(w)) } catch { /* a convenience only */ }
}
export function clearSaved() {
  try { window.localStorage.removeItem(SIDEBAR_KEY) } catch { /* ignore */ }
}
