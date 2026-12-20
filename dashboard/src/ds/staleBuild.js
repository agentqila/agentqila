// A tab left open across a rebuild asks for page files whose hashed names no longer exist ("Failed to fetch dynamically
// imported module"). That is not a fault: the page needs reloading once. Pure helpers plus a one-reload guard.

const KEY = 'cc_stale_reload_at'
const WINDOW_MS = 30000   // never reload twice inside this window, so a real outage cannot loop

/** Whether an error (or message) is a page file that is gone after a new build. */
export function isStaleChunkError(err) {
  const m = String((err && err.message) || err || '')
  return /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS/i.test(m)
}

/** True when a reload may happen now (none in the last 30 s); records the time. Storage may be blocked: then allow once per page life. */
export function mayReloadNow(now = Date.now(), storage) {
  let s = storage
  try { if (s === undefined && typeof window !== 'undefined') s = window.sessionStorage } catch { s = null }
  try {
    const last = s ? Number(s.getItem(KEY) || 0) : 0
    if (last && now - last < WINDOW_MS) return false
    if (s) s.setItem(KEY, String(now))
    return true
  } catch { return true }
}

/** Reload the page once for a stale-build error; returns whether it did. */
export function reloadForNewVersion(win = typeof window !== 'undefined' ? window : null, now = Date.now()) {
  if (!win || !mayReloadNow(now)) return false
  win.location.reload()
  return true
}

/** Install the global listeners (Vite's preload error and unhandled rejections of a stale import). */
export function installStaleBuildGuard(win = typeof window !== 'undefined' ? window : null) {
  if (!win || !win.addEventListener) return
  win.addEventListener('vite:preloadError', (e) => { if (reloadForNewVersion(win)) e.preventDefault() })
  win.addEventListener('unhandledrejection', (e) => { if (isStaleChunkError(e && e.reason)) reloadForNewVersion(win) })
}
