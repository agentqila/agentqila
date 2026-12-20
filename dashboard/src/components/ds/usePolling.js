import { useEffect, useRef, useState } from 'react'
import { createCoalescer, createPoller, isHidden } from '../../ds/polling'

// Polling that behaves: no timer while the tab is hidden, one refresh when it is shown again, +-10 percent jitter,
// exponential backoff (up to 5 minutes) while `run` throws or rejects, one read at a time. `run` is the page's own read;
// let it throw on a failed read to get the backoff (it may still record the failure itself first). `baseMs` is the
// cadence while all is well. Re-created when `deps` change; `enabled: false` stops it.
export function usePolling(run, baseMs, deps = [], { enabled = true } = {}) {
  const ref = useRef(run)
  ref.current = run
  useEffect(() => {
    if (!enabled) return undefined
    const poller = createPoller({ run: () => ref.current(), baseMs, hidden: () => isHidden() })
    const onVisibility = () => (isHidden() ? poller.hide() : poller.show())
    document.addEventListener('visibilitychange', onVisibility)
    poller.start()
    return () => { document.removeEventListener('visibilitychange', onVisibility); poller.stop() }
  }, [typeof baseMs === 'function' ? 0 : baseMs, enabled, ...deps]) // eslint-disable-line react-hooks/exhaustive-deps -- the caller names what the poll depends on
}

// `value`, but for a heavy read (`active`) it follows at most once per 15 s and never while the tab is hidden (the latest
// change is applied on show). Inactive: it is `value` itself. Use it for a live-event counter that would refetch 7d/30d.
export function useCoalescedValue(value, active, gapMs) {
  const [v, setV] = useState(value)
  const co = useRef(null)
  const applied = useRef(value)
  useEffect(() => {
    co.current = createCoalescer({ fire: x => { applied.current = x; setV(x) }, hidden: () => isHidden(), ...(gapMs ? { gapMs } : {}) })
    const onVisibility = () => { if (!isHidden()) co.current.flush() }
    document.addEventListener('visibilitychange', onVisibility)
    return () => { document.removeEventListener('visibilitychange', onVisibility); co.current.cancel() }
  }, [gapMs])
  useEffect(() => {
    if (Object.is(value, applied.current)) return
    if (!active) { co.current.cancel(); applied.current = value; setV(value); return }
    co.current.poke(value)
  }, [value, active])
  return v
}

// The current time, re-read every `ms` while the tab is visible (for "updated N s ago").
export function useNow(ms = 5000) {
  const [now, setNow] = useState(() => Date.now())
  usePolling(() => setNow(Date.now()), ms, [], { enabled: true })
  return now
}
