import React, { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import { fetchJson } from '../../runsShared'
import { MINUTES, cleanMinutes, staleUrl, summaryText, rows, noteText, READ_FAILED } from '../../ds/staleAgents'
import { pollWhileVisible } from '../../ds/polling'

/* Open runs with no activity for N minutes (GET /api/runs/stale; no schema change). `variant="count"` is the Overview
   line (a count and a link); the default is the Runs list chip, which opens the list. Wording is "no activity for N min",
   never a verdict: the proxy sees requests, not process exits. Refreshed on live events and every minute. */
export default function StaleAgents({ variant = 'chip', client = '' }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [minutes, setMinutes] = useState(5)
  const [open, setOpen] = useState(false)
  const [d, setD] = useState(null)
  const [failed, setFailed] = useState(false)
  const [tick, setTick] = useState(0)
  const live = useRef(true)
  useEffect(() => () => { live.current = false }, [])
  useEffect(() => {
    return pollWhileVisible(() => { if (live.current) setTick((n) => n + 1) }, 60000, { immediate: false })  // paused while hidden
  }, [])
  useEffect(() => {
    let dead = false
    fetchJson(staleUrl(minutes, client)).then((v) => { if (!dead) { setD(v); setFailed(false) } }).catch(() => { if (!dead) setFailed(true) })  // a failed refresh keeps the last answer
    return () => { dead = true }
  }, [minutes, client, debounced, tick])
  if (!d) {
    return failed ? <div className="text-xs font-mono text-gray-500" data-testid="stale-agents-failed">Quiet runs: {READ_FAILED}</div> : null
  }
  const list = rows(d)
  const quiet = d.count > 0
  if (variant === 'count') {
    return (
      <div className="glass-card p-3 flex flex-wrap items-center gap-2 text-xs font-mono" data-testid="stale-agents-count">
        <h3 className="text-sm font-bold text-white">Quiet runs</h3>
        <span className={quiet ? 'text-amber-300' : 'text-gray-400'} role="status" aria-live="polite">{summaryText(d)}</span>
        {failed ? <span className="text-gray-500">{READ_FAILED}</span> : null}
        {quiet ? <Link to="/runs" className="text-cyan-300 hover:underline">Open Runs</Link> : null}
      </div>
    )
  }
  return (
    <div className="space-y-1" data-testid="stale-agents-chip">
      <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
        <button type="button" aria-expanded={open} onClick={() => setOpen((o) => !o)} disabled={!quiet && !open}
          className={`px-2 py-1 rounded border ${quiet ? 'border-amber-400/40 text-amber-300 hover:bg-white/5' : 'border-white/10 text-gray-500'}`}>
          {summaryText(d)}
        </button>
        <span className="sr-only" role="status" aria-live="polite">{quiet ? 'Quiet runs found' : 'No quiet runs'}</span>
        {failed ? <span className="text-gray-500">{READ_FAILED}</span> : null}
        <label className="flex items-center gap-1 text-gray-400">quiet for
          <select value={minutes} onChange={(e) => setMinutes(cleanMinutes(e.target.value))} aria-label="Minutes without activity"
            className="px-1 py-0.5 bg-white/5 border border-white/10 rounded text-gray-200">
            {MINUTES.map((m) => <option key={m} value={m}>{m}+ min</option>)}
          </select>
        </label>
      </div>
      {open && quiet ? (
        <div className="glass-card p-3 space-y-1" aria-live="polite">
          <ul className="space-y-1">
            {list.map((r) => (
              <li key={r.key} className="text-xs font-mono text-gray-300">
                <Link to={r.href} className="text-cyan-300 hover:underline" title={r.run_id}>{String(r.run_id).slice(0, 8)}</Link> · {r.text}
              </li>
            ))}
          </ul>
          <p className="text-xs text-gray-500">{noteText(d)}</p>
        </div>
      ) : null}
    </div>
  )
}
