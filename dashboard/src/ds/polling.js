// Polling hygiene (usePolling, useCoalescedValue): timers that stop while the tab is hidden and refresh once when it is
// shown again, add jitter so tabs do not beat in step, back off after errors (up to 5 minutes), run one read at a time,
// and let live events refresh a heavy window at most once per 15 seconds. The scheduling is pure and testable: the
// clock, timers, randomness and visibility are all injected.

export const JITTER = 0.1
export const MAX_BACKOFF_MS = 5 * 60 * 1000
export const HEAVY_REFRESH_GAP_MS = 15 * 1000
/** Windows of this many hours or more are heavy reads (7d, 30d): a live event must not refetch them every time. */
export const HEAVY_HOURS = 168

/** `ms` with +-pct random spread (rand in [0,1)). */
export function jitter(ms, rand = Math.random, pct = JITTER) {
  return Math.max(0, Math.round(ms * (1 + (rand() * 2 - 1) * pct)))
}

/** The wait after `failures` consecutive errors: base, 2x, 4x ... capped at maxMs. */
export function backoffMs(baseMs, failures, maxMs = MAX_BACKOFF_MS) {
  const f = Math.max(0, Math.min(failures | 0, 30))
  return Math.min(maxMs, baseMs * 2 ** f)
}

/** The next wait: backoff, then jitter. */
export function nextDelay(baseMs, failures = 0, rand = Math.random) {
  return jitter(backoffMs(baseMs, failures), rand)
}

export function isHidden(doc = typeof document !== 'undefined' ? document : null) {
  return !!doc && (doc.visibilityState === 'hidden' || doc.hidden === true)
}

/** A poller around `run()` (sync or a promise). `baseMs` may be a function when the cadence changes with the answer. start() runs it now and then every ~baseMs; while hidden() it neither
 *  runs nor keeps a timer; show() (visibility became visible) runs it at once and resumes. One run at a time. A run
 *  that throws or rejects backs the cadence off; a success resets it. */
export function createPoller({ run, baseMs, hidden = () => false, setTimer = setTimeout, clearTimer = clearTimeout,
  rand = Math.random, immediate = true }) {
  let timer = null
  let busy = false
  let stopped = true
  let failures = 0
  const clear = () => { if (timer !== null) { clearTimer(timer); timer = null } }
  const schedule = () => {
    clear()
    if (stopped || hidden()) return
    timer = setTimer(tick, nextDelay(typeof baseMs === 'function' ? baseMs() : baseMs, failures, rand))
  }
  async function tick() {
    timer = null
    if (stopped) return
    if (hidden()) return  // resumed by show()
    if (busy) return      // one read at a time; the running one schedules the next
    busy = true
    try {
      await run()
      failures = 0
    } catch {
      failures += 1
    } finally {
      busy = false
      schedule()
    }
  }
  return {
    start() { stopped = false; failures = 0; if (immediate) return tick(); schedule(); return undefined },
    stop() { stopped = true; clear() },
    /** The tab became visible: refresh now. */
    show() { if (stopped) return undefined; clear(); return tick() },
    /** The tab was hidden: no timer. */
    hide() { clear() },
    get failures() { return failures },
    get busy() { return busy },
    get scheduled() { return timer !== null },
  }
}

/** At most one `fire(value)` per gapMs: the first poke runs at once, later pokes inside the gap collapse into one
 *  trailing run (the latest value). While hidden() nothing fires; flush() (tab shown) fires the pending one. */
export function createCoalescer({ fire, gapMs = HEAVY_REFRESH_GAP_MS, now = Date.now, hidden = () => false,
  setTimer = setTimeout, clearTimer = clearTimeout }) {
  let last = -Infinity
  let pending = false
  let value
  let timer = null
  const run = () => {
    if (timer !== null) { clearTimer(timer); timer = null }
    pending = false
    last = now()
    fire(value)
  }
  return {
    poke(v) {
      value = v
      if (hidden()) { pending = true; return 'held' }
      const wait = last + gapMs - now()
      if (wait <= 0) { run(); return 'fired' }
      pending = true
      if (timer === null) timer = setTimer(() => { timer = null; if (hidden()) return; run() }, wait)
      return 'delayed'
    },
    flush() { if (pending && !hidden()) run() },
    cancel() { if (timer !== null) clearTimer(timer); timer = null; pending = false },
    get pending() { return pending },
  }
}

/** For an effect that polls: createPoller around `run` that stops while `doc` is hidden and refreshes once when it is
 *  shown again (one read at a time, so a slow read is never doubled). Returns the cleanup. `immediate: false` when the
 *  caller already made the first read. */
export function pollWhileVisible(run, baseMs, { immediate = true, doc = typeof document !== 'undefined' ? document : null,
  setTimer = setTimeout, clearTimer = clearTimeout, rand = Math.random } = {}) {
  const poller = createPoller({ run, baseMs, hidden: () => isHidden(doc), setTimer, clearTimer, rand, immediate })
  const onVisibility = () => (isHidden(doc) ? poller.hide() : poller.show())
  if (doc && doc.addEventListener) doc.addEventListener('visibilitychange', onVisibility)
  poller.start()
  return () => { if (doc && doc.removeEventListener) doc.removeEventListener('visibilitychange', onVisibility); poller.stop() }
}
