// The alert log: every toast (the `cc-toast` event) is also written here, so an alert that has faded can still be read from the bell at the
// top right. Pure module (node --test covers it); the bell component only subscribes. Kept for the browser session (sessionStorage), newest first.

export const LOG_KEY = 'cc.alert-log'
export const MAX_ALERTS = 100
const TYPES = ['error', 'warning', 'success', 'info']

let items = []      // [{id, at, type, message, read}], newest first
let seq = 0
let loaded = false
const subs = new Set()

const store = () => { try { return typeof sessionStorage !== 'undefined' ? sessionStorage : null } catch { return null } }

function load() {
  if (loaded) return
  loaded = true
  try {
    const raw = store() && store().getItem(LOG_KEY)
    const list = raw ? JSON.parse(raw) : []
    if (Array.isArray(list)) {
      items = list.filter(a => a && typeof a.message === 'string').slice(0, MAX_ALERTS)
      seq = items.reduce((m, a) => Math.max(m, Number(a.id) || 0), 0)
    }
  } catch { items = [] }
}

function save() {
  try { if (store()) store().setItem(LOG_KEY, JSON.stringify(items)) } catch { /* the in-memory log still holds */ }
}

const emit = () => { for (const f of Array.from(subs)) { try { f() } catch { /* a bad subscriber must not stop the others */ } } }

export const normalizeType = (t) => (TYPES.includes(t) ? t : 'info')

/** Add one alert (a toast's detail: {message, type}); returns the stored entry, or null for an empty message. */
export function recordAlert(detail, now = Date.now()) {
  load()
  const message = detail && detail.message != null ? String(detail.message).trim() : ''
  if (!message) return null
  const a = { id: ++seq, at: now, type: normalizeType(detail.type), message, read: false }
  items = [a, ...items].slice(0, MAX_ALERTS)
  save(); emit()
  return a
}

export function getAlerts() { load(); return items }
export function unreadCount() { load(); return items.filter(a => !a.read).length }
export function markAllRead() { load(); if (!items.some(a => !a.read)) return; items = items.map(a => (a.read ? a : { ...a, read: true })); save(); emit() }
export function clearAlerts() { load(); if (!items.length) return; items = []; save(); emit() }

/** The worst unread type, for the badge colour: error > warning > info/success; null when all are read. */
export function worstUnread() {
  load()
  const un = items.filter(a => !a.read)
  if (!un.length) return null
  return ['error', 'warning'].find(t => un.some(a => a.type === t)) || 'info'
}

export const subscribeAlerts = (cb) => { subs.add(cb); return () => { subs.delete(cb) } }
// A snapshot string for useSyncExternalStore: changes whenever the log does.
export const alertsSnapshot = () => { load(); return `${items.length}:${seq}:${items.filter(a => !a.read).length}` }

/** "just now", "3 min ago", "2 h ago", else the date. */
export function ago(at, now = Date.now()) {
  const s = Math.max(0, Math.round((now - at) / 1000))
  if (s < 45) return 'just now'
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return new Date(at).toLocaleDateString()
}

let installed = false
/** Start listening for toasts (once). Safe to call from several components. */
export function installAlertLog() {
  if (installed || typeof window === 'undefined' || !window.addEventListener) return
  installed = true
  window.addEventListener('cc-toast', (e) => { recordAlert(e && e.detail) })
}

/** Test hook: forget everything. */
export function _resetAlertLog() { items = []; seq = 0; loaded = true; save(); emit() }
