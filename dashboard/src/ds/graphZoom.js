// Zoom maths of the pipeline flow graph, pure. 1 (100%) is the legible baseline (the drawing at 1.25x its units); the user may go below it.
export const ZOOM_MIN = 0.4
export const ZOOM_MAX = 2.5
export const ZOOM_STEP = 1.15
export const ZOOM_KEY = 'cc.flow-zoom'
export const PAN_SLOP = 4   // px of pointer travel before a press counts as a drag, not a click

const round2 = (n) => Math.round(n * 100) / 100

export function clampZoom(z) {
  const n = Number(z)
  if (!Number.isFinite(n)) return 1
  return round2(Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, n)))
}

/** One step in or out (dir > 0 in, < 0 out). */
export function stepZoom(z, dir) { return clampZoom(dir > 0 ? z * ZOOM_STEP : z / ZOOM_STEP) }

/** Zoom after a wheel / pinch delta (deltaY < 0 zooms in). */
export function wheelZoom(z, deltaY) {
  const d = Number(deltaY)
  if (!Number.isFinite(d) || d === 0) return clampZoom(z)
  return clampZoom(z * Math.exp(-Math.max(-120, Math.min(120, d)) * 0.0025))
}

/** The zoom that fits the drawing to the card width, never below the legibility baseline of 1 (a card too narrow scrolls instead). */
export function autoZoom(viewW, contentW) {
  if (!(viewW > 0) || !(contentW > 0)) return 1
  return clampZoom(Math.max(1, viewW / contentW))
}

/** The scroll offset that keeps the point under the pointer still when the zoom changes from `from` to `to`. */
export function scrollAfterZoom(scroll, pointer, from, to) {
  if (!(from > 0) || !(to > 0)) return Math.max(0, scroll)
  return Math.max(0, Math.round((scroll + pointer) * (to / from) - pointer))
}

/** How far the drawing can be panned: [0, max]. */
export function panBounds(contentW, viewW) { return { min: 0, max: Math.max(0, Math.round(contentW - viewW)) } }
export function clampPan(scroll, contentW, viewW) { const b = panBounds(contentW, viewW); return Math.min(b.max, Math.max(b.min, scroll)) }

/** True once a press has moved far enough to be a drag (the click that follows must then be ignored). */
export function isDrag(dx, dy) { return Math.hypot(dx, dy) > PAN_SLOP }

/** The key's zoom action, or null. */
export function zoomKey(key) {
  if (key === '+' || key === '=') return 'in'
  if (key === '-' || key === '_') return 'out'
  if (key === '0') return 'reset'
  return null
}

export function parseZoom(raw) {
  if (raw == null || raw === '' || raw === 'fit') return null
  const n = Number(raw)
  return Number.isFinite(n) ? clampZoom(n) : null
}
export function loadZoom() { try { return parseZoom(window.localStorage.getItem(ZOOM_KEY)) } catch { return null } }
export function saveZoom(z) { try { if (z == null) window.localStorage.removeItem(ZOOM_KEY); else window.localStorage.setItem(ZOOM_KEY, String(z)) } catch { /* a convenience only */ } }
