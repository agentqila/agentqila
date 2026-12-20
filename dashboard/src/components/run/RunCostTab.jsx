import React from 'react'
import { Link } from 'react-router-dom'
import { costView } from '../../ds/runCostView'
import { runTabUrl } from '../../runsShared'
import { scopeUrl, runScope } from '../../ds/scope'

/* The Cost and savings lens of this run. Every figure is the Overview's own (ds/runCostView.js reads the same GET /api/runs/{id} answer
   with the same formatters), so it matches the Overview and the Runs list. */
export default function RunCostTab({ data, runId }) {
  const v = costView(data)
  return (
    <div className="space-y-4" data-testid="run-cost-tab">
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
        {v.tiles.map((t) => (
          <div key={t.id} className="glass-card p-4" title={t.title || undefined} data-testid={`run-cost-${t.id}`}>
            <div className="cc-text-label uppercase tracking-wider text-gray-500 font-mono">{t.label}</div>
            <div className="text-xl font-bold text-white mt-1 font-mono">{t.value}</div>
            {t.sub ? <div className="cc-text-meta text-gray-400 mt-1 truncate">{t.sub}</div> : null}
          </div>
        ))}
      </div>
      {v.truncated ? <div className="cc-text-meta text-amber-300 font-mono">Very large run: the cost split and turn costs use the first 20,000 calls only.</div> : null}
      <div className="glass-card p-4">
        <h3 className="text-sm font-bold text-white mb-3">Cost split</h3>
        {v.splitTotal > 0 ? (
          <>
            <div className="flex h-3 rounded overflow-hidden mb-3" role="img" aria-label="Cost split">
              {v.split.map((s) => <div key={s.key} title={`${s.label}: ${s.usd}`} style={{ width: `${s.width}%`, background: s.color }} />)}
            </div>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 text-xs font-mono">
              {v.split.map((s) => (
                <div key={s.key}><div className="text-gray-400">{s.label}</div><div className="text-white">{s.usd} <span className="text-gray-500">({s.pct}%)</span></div></div>
              ))}
            </div>
          </>
        ) : <div className="text-xs text-gray-500 font-mono">No priced usage recorded for this run yet.</div>}
      </div>
      <div className="glass-card p-4 overflow-x-auto">
        <h3 className="text-sm font-bold text-white mb-3">Cost per turn</h3>
        {!v.turns.length ? <div className="text-xs text-gray-500 font-mono">No turns recorded.</div> : (
          <table className="w-full text-xs font-mono">
            <thead><tr className="text-gray-500 text-left border-b border-white/5"><th className="py-1 pr-3">Turn</th><th className="pr-3 text-right">Requests</th><th className="pr-3 text-right">Cost</th><th className="text-right">Cache misses</th></tr></thead>
            <tbody>
              {v.turns.map((t) => (
                <tr key={t.turn} className="border-b border-white/5 text-gray-300">
                  <td className="py-1.5 pr-3"><Link to={runTabUrl(runId, 'timeline', { turn: t.turn })} className="text-cyan-300 hover:underline">{t.turn ? `Turn ${t.turn}` : 'Before the first turn'}</Link></td>
                  <td className="pr-3 text-right">{t.requests}</td>
                  <td className="pr-3 text-right">{t.approximate ? '≈' : ''}{t.cost}</td>
                  <td className="text-right">{t.misses}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      <div className="glass-card p-4 text-xs font-mono text-gray-300" data-testid="run-cost-cache">
        Cache health: {v.cache.status === 'warning' ? 'unexpected cache misses' : 'behaving as expected'} · {v.cache.misses} miss(es) · {v.cache.cost}{v.cache.cause ? ` · most common: ${v.cache.cause}` : ''}
        <div className="mt-2"><Link to={scopeUrl('/cost/savings', runScope(runId))} className="text-cyan-300 hover:underline">Compression for this run →</Link></div>
      </div>
    </div>
  )
}
