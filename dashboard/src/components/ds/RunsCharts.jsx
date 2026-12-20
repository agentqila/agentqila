import React, { useEffect, useMemo, useState } from 'react'
import { useStore } from '../../store'
import useLoad from './useLoad'
import Collapsible from './Collapsible'
import PathSplit from './PathSplit'
import TrendsSection from './TrendsSection'
import { useCoalescedValue } from './usePolling'
import { HEAVY_HOURS } from '../../ds/polling'
import { seriesUrl } from '../../ds/series'
import LlmSpendPanel from '../LlmSpendPanel'
import { keepIfSame } from '../../ds/keepWhileRefreshing'
import { arr, num, fmtCost, fetchJson, errText, RUN_WINDOWS } from '../../runsShared'
import { chartsScopeNote } from '../../ds/clientFilter'

/* The charts of the Runs page: the pipeline across runs (open: a visit shows it without hunting), and LLM spend, path split and trends as
   folded sections that show their headline number while closed. Same reads as the Overview's panels (GET /api/overview for the graph and
   the spend, GET /api/series for the trends, GET /api/trace/fired for a selected stage), for the window the Runs page is showing. */
export default function RunsCharts({ win, client = '' }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const hours = (RUN_WINDOWS.find((w) => w.id === win) || RUN_WINDOWS[1]).hours
  const tick = useCoalescedValue(debounced, hours >= HEAVY_HOURS)
  const since = useMemo(() => new Date(Date.now() - hours * 3600e3).toISOString(), [hours, tick])
  const [ov] = useLoad(() => fetchJson(`/api/overview?since=${encodeURIComponent(since)}`), [since], { swr: `/api/overview?window=${win}` })
  const [trends, setTrends] = useState({})
  const [trendWin, setTrendWin] = useState(win)
  useEffect(() => { setTrendWin(win) }, [win])
  useEffect(() => {
    let dead = false
    for (const m of ['spend', 'latency', 'evaluation', 'overhead', 'anomalies', 'held']) {
      fetchJson(seriesUrl(m, trendWin)).then((x) => { if (!dead) setTrends((t) => keepIfSame(t, { ...t, [m]: x })) }).catch(() => {})
    }
    return () => { dead = true }
  }, [trendWin, tick])
  const data = ov.data
  const err = data ? null : (ov.error || null)
  const spend = (data && data.spend) || {}
  const status = err ? { text: 'Could not load', tone: 'error' } : !data ? { text: 'Loading…', tone: 'loading' } : null
  return (
    <section className="space-y-2" aria-label="Charts" data-testid="runs-charts">
      {client ? <p className="cc-text-label text-gray-400" data-testid="runs-charts-scope">{chartsScopeNote(client)}</p> : null}
      <Collapsible nested title="LLM spend" defaultOpen={false} remember testid="runs-chart-spend" status={status}
        count={data ? fmtCost(spend.cost, spend.approximate) : undefined}>
        <LlmSpendPanel refreshKey={tick} follow={client ? [client] : undefined} />
      </Collapsible>
      <div data-testid="runs-chart-paths"><PathSplit since={since} refreshKey={tick} /></div>
      <Collapsible nested title="Trends" defaultOpen={false} remember testid="runs-chart-trends" count="4 trends">
        <TrendsSection win={trendWin} trends={trends} onRange={setTrendWin} />
      </Collapsible>
    </section>
  )
}
