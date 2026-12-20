import React, { useCallback, useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useStore } from '../../store'
import { fetchJson } from '../../runsShared'
import RunStateChip from './RunStateChip'
import InfoTip from './InfoTip'
import EntityLink from './EntityLink'
import RunControls from './RunControls'
import { usePolling, useNow } from './usePolling'
import { readContextKey, isScopeChange } from '../../api'
import { cleanView, opsUrl, viewTabs, opsRows, EMPTY_TEXT } from '../../ds/runState'

/* The view: tabs (needs-me / waiting / stalled / all, counts from the route), one row per run with its state chip and
   evidence line. Props: d (the /api/runs/ops answer or null), view, onView, failed. */
export function OpsQueueView({ d, view, onView, failed = false, updatedAt = null, onRefresh }) {
  const [open, setOpen] = useState(null)
  const tabs = viewTabs(d, view)
  const rows = opsRows(d)
  const now = useNow(5000)
  return (
    <section className="glass-card p-3 space-y-2" data-testid="ops-queue" aria-label="Run states">
      <div className="flex flex-wrap items-center gap-2 text-xs font-mono" aria-label="Run state views">
        <h3 className="text-sm font-bold text-white mr-2">Run states</h3>
        <span className="cc-text-meta text-gray-400">Active work in the last 24 hours</span>
        {tabs.map((t) => (
          <button key={t.id} type="button" aria-pressed={t.current ? 'true' : 'false'} onClick={() => onView(t.id)}
            className={`px-2 py-1 rounded border ${t.current ? 'border-cyan-400/40 text-cyan-200' : 'border-white/10 text-gray-300 hover:bg-white/5'}`}>
            {t.label}{t.count !== null ? ` (${t.count})` : ''}
          </button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-2 cc-text-meta text-gray-400" role="status">
        {updatedAt ? <span>{failed ? 'Stale: refresh failed. ' : ''}Updated {Math.max(0, Math.floor((now - updatedAt) / 1000))} s ago.</span> : null}
        {onRefresh ? <button type="button" className="text-cyan-300" onClick={onRefresh}>Refresh run states</button> : null}
        <InfoTip label="About run states" align="left">Refreshes every 15 seconds while the page is visible. States are inferred from the requests the proxy saw; a state marked observed was seen directly.{d && d.note ? ` ${d.note}` : ''}</InfoTip>
      </div>
      {!d && failed ? <div className="text-xs font-mono text-gray-400" role="status">Run states could not be read; the list below is unaffected.</div> : null}
      {!d && !failed ? <div className="text-xs font-mono text-gray-400" role="status">Loading run states…</div> : null}
      {d && rows.length === 0 ? <div className="text-xs font-mono text-gray-400" data-testid="ops-queue-empty">{EMPTY_TEXT[view] || EMPTY_TEXT.all}</div> : null}
      {rows.length ? (
        <ul className="space-y-1">
          {rows.map((r) => (
            <li key={r.runId} className="space-y-1" data-testid="ops-row">
              <div className="flex flex-wrap items-baseline gap-2 text-xs font-mono">
                <EntityLink kind="run" id={r.runId} />
                {r.client ? <span className="text-gray-400">{r.client}</span> : null}
                <RunStateChip row={r.row} variant="line" />
                <button type="button" aria-expanded={open === r.runId ? 'true' : 'false'} aria-controls={`ops-actions-${r.runId}`}
                  aria-label={`Actions for ${r.runId.slice(0, 8)}`} onClick={() => setOpen(open === r.runId ? null : r.runId)}
                  className="px-2 py-0.5 rounded border border-white/10 text-gray-300 hover:bg-white/5">Actions</button>
              </div>
              <div id={`ops-actions-${r.runId}`}>{open === r.runId ? <RunControls runId={r.runId} /> : null}</div>
            </li>
          ))}
        </ul>
      ) : null}
      {d && d.truncated ? <div className="text-xs font-mono text-gray-400">Only the newest runs are shown.</div> : null}
    </section>
  )
}

/* The operations queue on the Runs page: GET /api/runs/ops, the view in the URL (`ops`), refreshed on live events. */
export default function OpsQueue({ client = '' }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [params, setParams] = useSearchParams()
  const view = cleanView(params.get('ops'))
  const epoch = useStore(s => s.scopeEpoch)
  const url = opsUrl(view, client)
  const context = readContextKey()
  const key = `${context}|${url}`
  const currentKey = useRef(key)
  currentKey.current = key
  const sequence = useRef(0)
  const [answer, setAnswer] = useState(null)
  const [failure, setFailure] = useState('')
  const refresh = useCallback(async () => {
    const id = ++sequence.current
    try {
      const data = await fetchJson(url)
      if (currentKey.current !== key || id !== sequence.current) return
      setAnswer({ key, data, at: Date.now() }); setFailure('')
    } catch (e) {
      if (currentKey.current === key && id === sequence.current && !isScopeChange(e)) setFailure(key)
      throw e
    }
  }, [key, url])
  usePolling(refresh, 15000, [key, epoch, debounced])
  useEffect(() => {
    const focus = () => { if (!document.hidden) refresh().catch(() => {}) }
    window.addEventListener('focus', focus)
    return () => { window.removeEventListener('focus', focus); sequence.current++ }
  }, [refresh])
  const shown = answer && answer.key === key ? answer : null
  const onView = v => { const p = new URLSearchParams(params); p.set('ops', v); setParams(p, { replace: true }) }
  return <OpsQueueView key={key} d={shown?.data || null} updatedAt={shown?.at} view={view} onView={onView}
    failed={failure === key} onRefresh={() => refresh().catch(() => {})} />
}
