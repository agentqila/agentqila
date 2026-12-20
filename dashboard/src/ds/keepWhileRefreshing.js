// Flicker guards shared by the pages: a background refresh keeps what is on screen.

/** Structural equality of two JSON-like values (what a polled read returns). */
export function sameJson(a, b) {
  if (Object.is(a, b)) return true
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false
  if (Array.isArray(a) !== Array.isArray(b)) return false
  if (Array.isArray(a)) return a.length === b.length && a.every((x, i) => sameJson(x, b[i]))
  const ka = Object.keys(a)
  if (ka.length !== Object.keys(b).length) return false
  return ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && sameJson(a[k], b[k]))
}

/** The state to set for a polled answer: the previous object itself when nothing changed (React then skips the render). */
export function keepIfSame(prev, next) {
  return sameJson(prev, next) ? prev : next
}

/** What a background refresh shows. `prev`: the state on screen; `next`: the refresh's answer.
 *  An absent answer (null/undefined: the read failed or came back empty-handed) never replaces content already shown. */
export function keepWhileRefreshing(prev, next) {
  if (next === null || next === undefined) return prev === undefined ? null : prev
  return keepIfSame(prev, next)
}

/** The state when a read starts again. `sameRead`: it is the same read asked again (reload(), a live event), so the
 *  data on screen stays and no loading is signalled (`revalidating` says a refresh is running). A different read
 *  (other window, other id) or no data yet signals loading as before. */
export function beginRun(prev, sameRead) {
  if (sameRead && prev && prev.data != null) return { ...prev, loading: false, error: '', revalidating: true }
  return { ...prev, loading: true, error: '' }
}
