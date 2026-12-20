import { useEffect, useMemo } from 'react'
import useLoad from '../useLoad'
import { pollWhileVisible } from '../../../ds/polling'
import { queryWidget } from '../../../ds/widgetsApi'
import { DEFAULT_POLL_MS, stableKey } from '../../../ds/widgets'

/* One widget's query: POST /api/widgets/query through useLoad, re-read when the spec or the global filter changes, and
   polled while the tab is visible (pollWhileVisible stops while hidden). The old answer stays on screen during a refresh
   (useLoad keeps `data` for a re-run of the same read). `fetcher(spec, filter)` resolves to {rows, asOf, error} and
   never throws (the default is ds/widgetsApi queryWidget); a throw anyway lands in `error`, so it is never blank.
   Returns [{loading, revalidating, data, error}, reload]. kind 'panel' does not query. */
export default function useWidgetQuery(spec, filter, { fetcher = queryWidget, pollMs = DEFAULT_POLL_MS, enabled = true } = {}) {
  const on = enabled && !!spec && spec.kind !== 'panel'
  const key = useMemo(() => `${stableKey(spec)}|${stableKey(filter)}`, [spec, filter])
  const [q, reload] = useLoad(() => (on ? fetcher(spec, filter) : Promise.resolve(null)), [key, on])
  useEffect(() => {
    if (!on || !pollMs) return undefined
    return pollWhileVisible(async () => { reload() }, pollMs, { immediate: false })
  }, [on, pollMs, reload])
  return [q, reload]
}
