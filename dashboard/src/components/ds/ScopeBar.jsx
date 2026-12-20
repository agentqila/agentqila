import React from 'react'
import { Link } from 'react-router-dom'
import NoData from './NoData'
import ScopeSearch from './ScopeSearch'
import InfoTip from './InfoTip'
import { RANGES, crumbs, isNarrow, isRunScoped, isLifetimeScoped, overallScope, agentScope, runsScope, scopeSummary, supports, widen, NOT_AVAILABLE } from '../../ds/scope'

const pill = on => `px-2.5 py-1 text-xs font-mono rounded-full transition-colors ${on ? 'bg-cyan-500/20 text-cyan-200 shadow-[inset_0_0_0_1px_rgba(34,211,238,0.35)]' : 'text-gray-400 hover:text-white'}`

/* The shared scope control of the analytic views. Props: scope (ds/scope), setScope(scope), view ('topology',
   'heatmap', 'lineage', 'datahandled', 'toolgraph': what the view can honour), clients (agent names to offer, or
   []), runName (label of the single run), note (a sentence the view adds about what it read), rangeNote (why the
   range cannot change here), children (extra controls), sessionName (label of the session), search (offer the run /
   session search; on by default when the view supports 'session'). Narrowing is by URL (the parent owns the router); the
   breadcrumb 'Overall' is a one-click widen. Scope is always stated in words, never by colour alone. */
export default function ScopeBar({ scope, setScope, view = 'default', clients = [], runName, sessionName, note, rangeNote, overallLabel = 'Show overall', search, children }) {
  const trail = crumbs(scope, { runName, sessionName })
  const runScoped = isRunScoped(scope)
  const lifetime = isLifetimeScoped(scope)
  const showSearch = search !== undefined ? search : supports(view, 'session')
  const canAgent = supports(view, 'agent')
  const canRuns = supports(view, 'runs')
  return (
    <div className="glass-card p-3 space-y-2" data-testid="scope-bar" role="group" aria-label="Scope">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <nav aria-label="Scope" className="text-xs font-mono flex flex-wrap items-center gap-1" data-testid="scope-crumbs">
          <span className="text-gray-500">Scope:</span>
          {trail.map((c, i) => (
            <React.Fragment key={i}>
              {i ? <span aria-hidden="true" className="text-gray-600">&gt;</span> : null}
              {c.scope ? <button type="button" className="text-cyan-300 hover:underline" onClick={() => setScope(c.scope)} title="Widen to everything in this time range">{c.label}</button>
                : <span className="text-white font-semibold" aria-current="page">{c.label}</span>}
            </React.Fragment>
          ))}
          {isNarrow(scope) ? <button type="button" className={`${pill(false)} border border-white/10`} onClick={() => setScope(widen(scope))} data-testid="scope-widen">{overallLabel}</button> : null}
        </nav>
        {!lifetime ? (
          <div className="flex items-center gap-0.5 p-0.5 rounded-full bg-black/40 border border-white/5" role="group" aria-label="Time range" data-testid="scope-range">
            {rangeNote ? <span className="text-[11px] font-mono text-gray-500" data-testid="scope-range-note">{rangeNote}</span>
              : RANGES.map(r => <button key={r.id} type="button" aria-pressed={scope.range === r.id} className={pill(scope.range === r.id)} onClick={() => setScope({ ...scope, range: r.id })}>{r.label}</button>)}
          </div>
        ) : null}
        {canAgent && clients.length > 0 ? (
          <label className="flex items-center gap-1 text-[11px] font-mono text-gray-400">Agent
            <select aria-label="Agent" value={scope.kind === 'agent' ? scope.agent : ''} onChange={e => setScope(e.target.value ? agentScope(e.target.value, scope.range) : overallScope(scope.range))}
              className="bg-black/40 border border-white/10 rounded px-2 py-1 text-[11px] text-gray-300 font-mono">
              <option value="">All agents</option>
              {clients.map(c => <option key={c} value={c}>{c}</option>)}
            </select>
          </label>
        ) : null}
        {children}
        {showSearch ? <div className="ml-auto"><ScopeSearch scope={scope} setScope={setScope} view={view} /></div> : null}
      </div>
      {scope.kind === 'runs' ? (
        <div className="flex flex-wrap items-center gap-1 text-[11px] font-mono" data-testid="scope-runs">
          <span className="text-gray-500">Selected:</span>
          {scope.runIds.map(id => (
            <span key={id} className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-white/10 text-gray-200">
              <Link to={`/runs/${id}`} className="hover:text-cyan-300">{id.slice(0, 8)}</Link>
              <button type="button" aria-label={`Remove run ${id.slice(0, 8)} from the selection`} className="text-gray-400 hover:text-white" onClick={() => setScope(runsScope(scope.runIds.filter(x => x !== id), scope.range))}>x</button>
            </span>
          ))}
        </div>
      ) : null}
      <div className="text-[11px] font-mono text-gray-400" data-testid="scope-summary">{scopeSummary(scope)}
        <InfoTip className="ml-1.5" label="What this scope covers and what it cannot split">
          {note ? <div className="mb-1">{note}</div> : null}
          <div data-testid="scope-unavailable"><NoData id="scope.namespace" compact /> {NOT_AVAILABLE.namespace}{!canRuns && !runScoped ? ` ${NOT_AVAILABLE.runs}` : ''}</div>
        </InfoTip>
      </div>
    </div>
  )
}
