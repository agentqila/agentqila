import { useEffect, useState } from 'react'
import { apiFetch } from '../api'
import ClientFilter from './ClientFilter'
import useClientSelection from './useClientSelection'
import { clientTitle } from '../ds/clientFilter'
import { coverageNotes, summaryColumns, summaryHeadline, typeRows } from '../ds/delegation'

const DAYS = [7, 14, 30]

/* Cost > By agent, #delegation: how runs use sub-agents (shape, orchestrator share, plans) per client, and the
   per sub-agent type statistics. Partial answers are separate notes (cut nodes, dropped families, redo flags). */
export default function DelegationSummary() {
  const [days, setDays] = useState(7)
  const sel = useClientSelection(days)
  const [st, setSt] = useState({ q: null, d: null, err: '' })
  const q = `${days}|${sel.clientsQ}`
  useEffect(() => {
    let dead = false
    apiFetch(`/api/delegation/summary?days=${days}${sel.clientsQ ? `&clients=${sel.clientsQ}` : ''}`)
      .then(r => r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))
      .then(d => { if (!dead) setSt({ q, d, err: '' }) })
      .catch(e => { if (!dead) setSt(p => ({ q, d: p.q === q ? p.d : null, err: String(e.message || e) })) })
    return () => { dead = true }
  }, [days, sel.clientsQ, q])
  const d = st.q === q ? st.d : null
  const cols = d && d.available ? summaryColumns(d) : []
  const types = d && d.available ? typeRows(d.types) : []
  return (
    <section id="delegation" className="glass-card p-5 space-y-3 scroll-mt-20" aria-labelledby="delegation-h" data-testid="delegation-summary">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div>
          <h3 id="delegation-h" className="text-sm font-bold text-gray-200">Sub-agents and plans · {clientTitle(sel.selected, sel.all)}</h3>
          <p className="text-[11px] text-gray-500">How runs split work across sub-agents; a family is a root run and its sub-agents</p>
        </div>
        <div className="flex gap-1" role="group" aria-label="Days for delegation">
          {DAYS.map(n => (
            <button key={n} type="button" onClick={() => setDays(n)} aria-pressed={days === n}
              className={`px-2.5 py-1 rounded text-[11px] font-mono ${days === n ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{n}d</button>
          ))}
        </div>
      </div>
      <ClientFilter list={sel.list} selected={sel.selected} onChange={sel.setSelected} announce={false} groupLabel="Filter delegation by client" />
      {!d && <p className="text-xs text-cyan-400 font-mono animate-pulse">{st.err ? `Could not load: ${st.err}` : 'Loading delegation…'}</p>}
      {d && d.available === false && <p className="text-xs text-amber-400" role="alert">{d.reason}</p>}
      {d && d.available && !cols.length && <p className="text-xs text-gray-500">No runs in this window.</p>}
      {d && d.available && cols.length > 0 && (
        <>
          <p className="text-sm text-white" data-testid="delegation-headline">{summaryHeadline(d)}</p>
          {coverageNotes(d).map(n => <p key={n.code} className="text-[10px] text-amber-300">{n.text}</p>)}
          <div className="overflow-x-auto">
            <table className="text-xs font-mono w-full">
              <thead><tr className="text-gray-500 text-left border-b border-white/5"><th className="py-1 pr-3 font-normal">Measure</th>
                {cols.map(c => <th key={c.key} className="pr-3 font-normal text-gray-300">{c.label}</th>)}</tr></thead>
              <tbody>
                {cols[0].rows.map((r, i) => (
                  <tr key={r[0]} className="border-b border-white/5 text-gray-300">
                    <th scope="row" className="py-1 pr-3 text-left font-normal text-gray-400">{r[0]}</th>
                    {cols.map(c => <td key={c.key} className="pr-3">{c.rows[i][1]}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {types.length > 0 && (
            <div className="overflow-x-auto">
              <p className="text-[11px] text-gray-400 mb-1">Sub-agent types (errors are per model call; redo = run judged redone)</p>
              <table className="text-[11px] font-mono w-full">
                <thead><tr className="text-gray-500 text-left"><th className="font-normal pr-3">Type</th><th className="font-normal pr-3">Runs</th><th className="font-normal pr-3">Median cost</th><th className="font-normal pr-3">Total</th><th className="font-normal pr-3">Median time</th><th className="font-normal pr-3">Tool errors</th><th className="font-normal pr-3">Redo</th><th className="font-normal">Verdict</th></tr></thead>
                <tbody>
                  {types.map(t => (
                    <tr key={t.key} className="text-gray-300 border-t border-white/5">
                      <td className="pr-3">{t.label}</td><td className="pr-3">{t.runs}</td><td className="pr-3">{t.cost}</td><td className="pr-3">{t.total}</td>
                      <td className="pr-3">{t.wall}</td><td className="pr-3">{t.errors}</td><td className="pr-3">{t.redo}</td><td>{t.verdict}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  )
}
