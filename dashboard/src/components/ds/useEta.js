import { useEffect, useRef, useState } from 'react'
import { usePolling } from './usePolling'
import { fetchJson } from '../../runsShared'
import { RUN_POLL_MS, LIST_POLL_MS } from '../../ds/eta'
import { keepIfSame } from '../../ds/keepWhileRefreshing'

// Polls a read while the tab is visible. A failed read becomes `fallback` (the ETA never blocks a page).
function usePolled(path, ms, pick, fallback) {
  const [value, setValue] = useState(null)
  const cur = useRef(path)
  cur.current = path
  useEffect(() => { setValue(null) }, [path])
  // Paused while the tab is hidden, refreshed when shown, jittered, backing off while the read fails.
  usePolling(() => {
    const mine = path
    return fetchJson(path).then((d) => { if (cur.current === mine) setValue((v) => keepIfSame(v, pick(d))) }, (e) => { if (cur.current === mine) setValue((v) => keepIfSame(v, fallback)); throw e })
  }, ms, [path, ms], { enabled: !!path })
  return value
}

const UNAVAILABLE = { state: 'unavailable', reason: 'error' }

/** The estimate of one run (15 s poll), or null until it has loaded. */
export function useRunEta(runId) {
  return usePolled(runId ? `/api/runs/${runId}/eta` : '', RUN_POLL_MS, (d) => (d && d.eta) || UNAVAILABLE, UNAVAILABLE)
}

/** The live-run estimates ({runs, counts, ...}, 30 s poll), or null until loaded; `{runs: []}` when the read fails. */
export function useEtaLive(enabled = true) {
  return usePolled(enabled ? '/api/eta/live' : '', LIST_POLL_MS, (d) => d || { runs: [], counts: {} }, { runs: [], counts: {} })
}
