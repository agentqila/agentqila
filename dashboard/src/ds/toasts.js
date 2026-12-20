// What a toast is, once, for both shells (App.jsx draws the Classic ones, shell-modern/ModernShell.jsx the modern ones).
// An error toast says what happened and what to do (ds/errorWords.js: never raw JavaScript text) and STAYS until the person dismisses it;
// the other kinds vanish by themselves. Errors are announced as alerts, the rest politely.
import { errorWords } from './errorWords.js'

export const MAX_TOASTS = 5
export const AUTO_CLOSE_MS = 4000

/** The toast to draw for a cc-toast event detail: {type, message, sticky, role, duration}. duration is null for a sticky toast. */
export function normalizeToast(detail) {
  const d = detail || {}
  const type = ['error', 'warning', 'success', 'info'].includes(d.type) ? d.type : 'info'
  const sticky = type === 'error'
  const message = type === 'error' ? errorWords(d.message) : String(d.message == null ? '' : d.message)
  return { type, message, sticky, role: sticky ? 'alert' : 'status', duration: sticky ? null : (Number(d.duration) > 0 ? Number(d.duration) : AUTO_CLOSE_MS) }
}

/** Add a toast to the list (newest last, at most MAX_TOASTS; a sticky error is the last to be pushed out). */
export function pushToast(list, toast, id) {
  const next = [...list, { ...toast, id }]
  if (next.length <= MAX_TOASTS) return next
  const drop = next.findIndex(t => !t.sticky)
  return drop === -1 ? next.slice(-MAX_TOASTS) : next.filter((_, i) => i !== drop)
}
