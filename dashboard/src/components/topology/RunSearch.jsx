import React, { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { NoData, NoCell } from '../ds/Wf'
import InfoTip from '../ds/InfoTip'
import { arr, fetchJson, errText, fmtWhen, fmtCost } from '../../runsShared'
import { RANGES, rangeOf } from '../../ds/scope'
import { searchRequest, applyStatus, resultRow, searchNote, isFullId, STATUS_WORDS } from '../../ds/runSearch'

const pill = on => `px-2.5 py-1 text-xs font-mono rounded-full transition-colors ${on ? 'bg-cyan-500/20 text-cyan-200 shadow-[inset_0_0_0_1px_rgba(34,211,238,0.35)]' : 'text-gray-400 hover:text-white'}`
const STATUS_COLOR = { active: 'text-emerald-300', ended: 'text-gray-300' }

/* The Topology page's starting point: search the runs, pick one, and only then is a graph drawn. Matches the run id
   (prefix or full), title, agent/client and model on the server (GET /api/runs?q=), and the status words
   (active, ended, errors) here over the newest runs. Props: range, setRange(id), onOpen(runId), onOverall(). */
export default function RunSearch({ range, setRange, onOpen, onOverall }) {
  const [text, setText] = useState('')
  const [debounced, setDebounced] = useState('')
  const [state, setState] = useState({ key: '', runs: null, error: null })
  const [cur, setCur] = useState(0)
  useEffect(() => { const t = setTimeout(() => setDebounced(text), 250); return () => clearTimeout(t) }, [text])
  const req = useMemo(() => searchRequest(debounced, range), [debounced, range])
  const key = `${req.params.get('q') || ''}|${req.mode}|${range}`
  useEffect(() => {
    let dead = false
    setState(s => ({ key, runs: s.runs, error: null }))
    fetchJson(`/api/runs?${req.params}`).then(d => { if (!dead) setState({ key, runs: arr(d && d.runs), error: null }) })
      .catch(e => { if (!dead) setState({ key, runs: null, error: errText(e) }) })
    return () => { dead = true }
  }, [key]) // eslint-disable-line react-hooks/exhaustive-deps
  const rows = useMemo(() => applyStatus(state.runs, req.status).map(resultRow), [state.runs, req.status])
  useEffect(() => { setCur(0) }, [state.runs, req.status])
  const loading = state.runs === null && !state.error
  const stale = state.key !== key && state.runs !== null
  const full = isFullId(text) ? text.trim().toLowerCase() : ''
  const onKey = e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setCur(c => Math.min(rows.length - 1, c + 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setCur(c => Math.max(0, c - 1)) }
    else if (e.key === 'Enter') { if (rows[cur]) onOpen(rows[cur].id); else if (full) onOpen(full) }
  }
  return (
    <div className="glass-card p-4 space-y-3" data-testid="run-search">
      <div>
        <h2 className="text-sm font-bold text-white">Find a run</h2>
        <div className="text-[11px] text-gray-500 font-mono">Search runs <InfoTip label="How to search for a run">The topology is drawn for a run. Search by run id (start or whole), title, agent, model, or a status (active, ended, errors), then open its topology.</InfoTip></div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex-1 min-w-[16rem] flex items-center gap-2 px-3 py-2 rounded-full bg-black/40 border border-white/10 focus-within:border-cyan-400/60 transition-colors">
          <svg aria-hidden="true" viewBox="0 0 20 20" width="14" height="14" className="text-gray-500" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round"><circle cx="8.5" cy="8.5" r="5.5" /><path d="M13 13l4 4" /></svg>
        <input type="search" value={text} onChange={e => setText(e.target.value)} onKeyDown={onKey} autoFocus maxLength={64}
          placeholder="Run id, title, agent, model or status" aria-label="Search runs" role="combobox" aria-expanded={rows.length > 0} aria-controls="run-search-list"
          aria-activedescendant={rows[cur] ? `run-search-${rows[cur].id}` : undefined}
          className="flex-1 bg-transparent outline-none text-xs text-gray-200 font-mono placeholder:text-gray-600" data-testid="run-search-input" />
        </label>
        <div className="flex items-center gap-0.5 p-0.5 rounded-full bg-black/40 border border-white/5" role="group" aria-label="Time range">
          {RANGES.map(r => <button key={r.id} type="button" aria-pressed={range === r.id} className={pill(range === r.id)} onClick={() => setRange(r.id)}>{r.label}</button>)}
        </div>
      </div>
      <div className="text-[11px] font-mono text-gray-400" data-testid="run-search-note" role="status">
        {loading ? 'Searching…' : state.error ? '' : searchNote(req, rows.length, rangeOf(range).label)}{stale ? ' (updating…)' : ''}
        {' '}Statuses: {STATUS_WORDS.join(', ')} come from what the proxy and the run record. Namespace is not searched: <NoData id="scope.namespace" compact />
      </div>
      {state.error ? <div className="text-xs text-red-400 font-mono">{state.error}</div> : null}
      {full && !rows.some(r => r.id === full) && !loading ? (
        <div className="text-xs font-mono text-gray-300" data-testid="run-search-direct">That is a whole run id and it is not in this range. <button type="button" className="text-cyan-300 hover:underline" onClick={() => onOpen(full)}>Open topology for {full.slice(0, 8)}</button></div>
      ) : null}
      {rows.length ? (
        <ul id="run-search-list" role="listbox" aria-label="Matching runs" className="space-y-1" data-testid="run-search-results">
          {rows.map((r, i) => (
            <li key={r.id} id={`run-search-${r.id}`} role="option" aria-selected={i === cur} onMouseEnter={() => setCur(i)}
              className={`flex flex-wrap items-center gap-x-4 gap-y-1 px-3 py-2 rounded-lg border text-[11px] font-mono transition-colors ${i === cur ? 'border-cyan-500/40 bg-cyan-500/5' : 'border-white/5 hover:bg-white/[0.03]'}`} data-testid="run-search-row">
              <Link to={`/runs/${r.id}`} className="text-cyan-300 hover:underline" title={r.id}>{r.short}</Link>
              <span className="text-white min-w-[8rem] max-w-[22rem] truncate" title={r.title}>{r.title || <NoCell id="topo.run_field" />}</span>
              <span className="text-gray-300">{r.client || <NoCell id="topo.run_field" />}</span>
              <span className="text-gray-500">{r.started ? fmtWhen(r.started) : <NoCell id="topo.run_field" />}</span>
              <span className={STATUS_COLOR[r.status] || 'text-gray-500'}>{r.status || <NoCell id="topo.run_field" />}{r.errors ? ` · ${r.errors} error${r.errors === 1 ? '' : 's'}` : ''}</span>
              <span className="text-gray-300">{r.cost == null ? <NoCell id="topo.run_field" /> : fmtCost(r.cost, r.costApprox)}</span>
              <span className="text-gray-400">{r.subagents == null ? <NoCell id="topo.run_field" /> : `${r.subagents} subagent${r.subagents === 1 ? '' : 's'}`}</span>
              <button type="button" onClick={() => onOpen(r.id)} className="ml-auto px-2 py-0.5 rounded bg-cyan-500/15 text-cyan-300 hover:bg-cyan-500/25" data-testid="run-search-open">Open topology</button>
            </li>
          ))}
        </ul>
      ) : (!loading && !state.error ? <div className="text-xs text-gray-500 font-mono" data-testid="run-search-none">No run matches{debounced ? ` "${debounced}"` : ''} in the last {rangeOf(range).label}. Try a longer range or a shorter id.</div> : null)}
      <div className="pt-2 border-t border-white/5 text-[11px] font-mono text-gray-500">
        Not looking for one run? <button type="button" className="text-cyan-300 hover:underline" onClick={onOverall} data-testid="topology-overall-link">Overall view (sampled)</button> <InfoTip label="What the overall view is">a sample of the delegating runs of the range, with the sample size stated.</InfoTip>
      </div>
    </div>
  )
}
