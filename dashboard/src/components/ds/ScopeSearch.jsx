import React, { useEffect, useRef, useState } from 'react'
import InfoTip from './InfoTip'
import useLoad from './useLoad'
import { fetchJson, fmtWhen, runTitle } from '../../runsShared'
import { fmtTokens } from '../../ds/series'
import { runScope, sessionScope, supports } from '../../ds/scope'
import { SESSION_LIMIT, sessionRows, unrecordedNote, runMatches, shortId } from '../../ds/scopeSearch'

const seg = on => `px-3 py-1 text-xs font-mono rounded-full transition-colors ${on ? 'bg-cyan-500/20 text-cyan-200 shadow-[inset_0_0_0_1px_rgba(34,211,238,0.35)]' : 'text-gray-400 hover:text-white'}`
const rowCls = cur => `w-full text-left px-3 py-2 rounded-lg transition-colors flex items-start gap-3 hover:bg-white/5 focus:bg-white/5 focus:outline-none ${cur ? 'bg-cyan-500/10 ring-1 ring-cyan-400/30' : ''}`

function useDebounced(value, ms = 250) {
  const [v, setV] = useState(value)
  useEffect(() => { const t = setTimeout(() => setV(value), ms); return () => clearTimeout(t) }, [value, ms])
  return v
}

const Magnifier = ({ className = '' }) => (
  <svg aria-hidden="true" viewBox="0 0 20 20" width="14" height="14" className={className} fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
    <circle cx="8.5" cy="8.5" r="5.5" /><path d="M13 13l4 4" />
  </svg>
)

const Chip = ({ children, tone = 'gray' }) => (
  <span className={`px-1.5 py-0.5 rounded-full text-[10px] font-mono whitespace-nowrap ${tone === 'green' ? 'bg-emerald-500/10 text-emerald-300' : tone === 'cyan' ? 'bg-cyan-500/10 text-cyan-300' : 'bg-white/5 text-gray-400'}`}>{children}</span>
)

const Skeleton = () => (
  <div className="space-y-2 p-1" aria-hidden="true">
    {[0, 1, 2].map(i => <div key={i} className="h-9 rounded-lg bg-white/5 animate-pulse" />)}
  </div>
)

const Note = ({ children, tone = 'gray', testid }) => (
  <div className={`px-3 py-2 text-[11px] font-mono ${tone === 'red' ? 'text-red-400' : 'text-gray-400'}`} data-testid={testid}>{children}</div>
)

/* Session list: recent sessions (newest activity first) with run count, start, client and tokens saved. The search
   matches the session id, a run title or the client. Runs with no recorded session are counted, never placed. */
function SessionList({ query, onPick, current }) {
  const q = useDebounced(query)
  const [r] = useLoad(() => fetchJson(`/api/scope/sessions?limit=${SESSION_LIMIT}&q=${encodeURIComponent(q)}`), [q])
  const rows = sessionRows(r.data)
  const note = unrecordedNote(r.data)
  return (
    <div data-testid="session-list">
      {r.error ? <Note tone="red">Could not load Session IDs: {r.error}</Note> : null}
      {r.loading && !r.data ? <Skeleton /> : null}
      {r.data && !rows.length ? (
        <Note testid="session-none">
          {q ? 'No Session ID matches this search.' : 'No Session ID recorded yet.'}{' '}
          {r.data.runs_total ? <InfoTip label="About Session IDs">The label an agent sends with each request; a run and its subagents share it.</InfoTip> : ''}
        </Note>
      ) : null}
      <ul className="max-h-72 overflow-auto space-y-0.5 pr-1">
        {rows.map(s => (
          <li key={s.id}>
            <button type="button" onClick={() => onPick(s.id)} aria-current={current === s.id ? 'true' : undefined} className={rowCls(current === s.id)}>
              <span aria-hidden="true" className="mt-0.5 w-6 h-6 shrink-0 rounded-md bg-cyan-500/10 text-cyan-300 text-[10px] font-mono flex items-center justify-center">{s.runs}</span>
              <span className="min-w-0 flex-1">
                <span className="block text-xs text-white truncate" title={s.id}>{s.label}</span>
                <span className="block text-[10px] font-mono text-gray-500 truncate">{s.short}{s.client ? ` · ${s.client}` : ''} · started {fmtWhen(s.started)}</span>
              </span>
              <span className="flex flex-col items-end gap-1 shrink-0">
                <Chip>{s.runs} run{s.runs === 1 ? '' : 's'}{s.subagents ? ` + ${s.subagents} subagent` : ''}</Chip>
                <Chip tone="green">{fmtTokens(s.tokens)} saved</Chip>
              </span>
            </button>
          </li>
        ))}
      </ul>
      {note ? <div className="px-3 pt-1 text-[10px] font-mono text-gray-500" data-testid="session-unrecorded">{note}</div> : null}
    </div>
  )
}

/* Run list: the newest runs of the last 30 days, filtered by id, title or client. */
function RunList({ query, onPick, current }) {
  const [r] = useLoad(() => fetchJson(`/api/runs?since=${encodeURIComponent(new Date(Date.now() - 30 * 24 * 3600e3).toISOString())}&limit=200&sort=recent`), [])
  const rows = runMatches(r.data && r.data.runs, query)
  return (
    <div data-testid="run-list">
      {r.error ? <Note tone="red">Could not load runs: {r.error}</Note> : null}
      {r.loading && !r.data ? <Skeleton /> : null}
      {r.data && !rows.length ? <Note>No run matches this search in the last 30 days.</Note> : null}
      <ul className="max-h-72 overflow-auto space-y-0.5 pr-1">
        {rows.map(x => (
          <li key={x.run_id}>
            <button type="button" onClick={() => onPick(x.run_id)} aria-current={current === x.run_id ? 'true' : undefined} className={rowCls(current === x.run_id)}>
              <span aria-hidden="true" className="mt-0.5 w-6 h-6 shrink-0 rounded-md bg-white/5 text-gray-400 text-[10px] font-mono flex items-center justify-center">▸</span>
              <span className="min-w-0 flex-1">
                <span className="block text-xs text-white truncate">{runTitle(x)}</span>
                <span className="block text-[10px] font-mono text-gray-500 truncate">{shortId(x.run_id)}{x.client ? ` · ${x.client}` : ''} · started {fmtWhen(x.started_at)}</span>
              </span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  )
}

/* The shared run / session search of a scope bar. Props: scope, setScope, view (ds/scope VIEWS: the session tab is
   offered only when the view supports 'session'). A search-field-shaped trigger opens a panel with a Sessions / Runs
   switch, a search box and the results as two-line rows; Esc or a click outside closes it. Picking narrows the view by
   URL like any other scope change. */
export default function ScopeSearch({ scope, setScope, view = 'default' }) {
  const canSession = supports(view, 'session')
  const [open, setOpen] = useState(false)
  const [tab, setTab] = useState(canSession ? 'session' : 'run')
  const [query, setQuery] = useState('')
  const box = useRef(null)
  const input = useRef(null)
  const pick = fn => id => { setScope(fn(id, scope.range)); setOpen(false) }
  const label = canSession ? 'Find a run or Session ID' : 'Find a run'

  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = e => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away)
    document.addEventListener('keydown', esc)
    if (input.current) input.current.focus()
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('keydown', esc) }
  }, [open])

  return (
    <div className="relative" data-testid="scope-search" ref={box}>
      <button type="button" aria-expanded={open} aria-haspopup="dialog" onClick={() => setOpen(!open)} data-testid="scope-search-toggle"
        className={`group w-full sm:w-96 flex items-center gap-2 px-3 py-1.5 rounded-full border text-xs font-mono transition-colors ${open ? 'border-cyan-400/60 bg-cyan-500/5 text-white' : 'border-white/10 bg-black/30 text-gray-400 hover:border-white/30 hover:text-white'}`}>
        <Magnifier className="text-gray-500 group-hover:text-cyan-300" />
        <span className="flex-1 text-left">{label}</span>
        <span aria-hidden="true" className={`text-[9px] transition-transform ${open ? 'rotate-180' : ''}`}>▾</span>
      </button>
      {open ? (
        <div className="absolute z-30 mt-2 w-full sm:w-[34rem] max-w-[calc(100vw-2rem)] rounded-xl border border-white/10 bg-[#0D1219] shadow-2xl shadow-black/60 p-3 space-y-3" role="search" aria-label={label}>
          <div className="flex flex-wrap items-center gap-2">
            {canSession ? (
              <div className="flex gap-0.5 p-0.5 rounded-full bg-black/40 border border-white/5" role="group" aria-label="Search in">
                <button type="button" aria-pressed={tab === 'session'} className={seg(tab === 'session')} onClick={() => setTab('session')}>Session IDs</button>
                <button type="button" aria-pressed={tab === 'run'} className={seg(tab === 'run')} onClick={() => setTab('run')}>Runs</button>
              </div>
            ) : null}
            <label className="flex-1 min-w-[10rem] flex items-center gap-2 px-3 py-1.5 rounded-full bg-black/40 border border-white/10 focus-within:border-cyan-400/60">
              <Magnifier className="text-gray-500" />
              <input ref={input} type="search" value={query} onChange={e => setQuery(e.target.value)}
                aria-label={tab === 'session' ? 'Search by Session ID, title or client' : 'Search runs by id, title or client'}
                placeholder={tab === 'session' ? 'Session ID, title or client' : 'Run id, title or client'}
                className="flex-1 bg-transparent outline-none text-xs font-mono text-gray-200 placeholder:text-gray-600" />
            </label>
          </div>
          {tab === 'session' && canSession
            ? <SessionList query={query} onPick={pick(sessionScope)} current={scope.sessionId} />
            : <RunList query={query} onPick={pick(runScope)} current={scope.runId} />}
          <div className="text-[10px] font-mono text-gray-600 flex justify-between"><span>Pick one to narrow this page to it.</span><span>Esc to close</span></div>
        </div>
      ) : null}
    </div>
  )
}
