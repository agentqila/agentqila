import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Legend } from 'recharts'
import { apiFetch } from '../api'
import ClientFilter from './ClientFilter'
import useClientSelection from './useClientSelection'
import { clientTitle } from '../ds/clientFilter'
import { TIME_COLORS } from '../ds/timeUse'
import { coverageNotes } from '../ds/delegation'
import { honesty, columns, headline, worstRows, viewKind, emptyText, promptUrl, BUCKET_LABELS } from '../ds/promptEffect'

const DAYS = [7, 14, 30]
const SERIES = [TIME_COLORS.model, TIME_COLORS.tools, TIME_COLORS.idle]
const INK = { muted: '#898781', grid: '#2c2c2a' }

/* Cost > By agent, #prompts: how each human prompt turned out (cost, errors, repeats, suspected rework), the waste
   index next to its components, and its relation to the prompt's clarity score, one column per client. */
export default function PromptEffectSection() {
  const [days, setDays] = useState(7)
  const sel = useClientSelection(days)
  const [st, setSt] = useState({ q: null, d: null, err: '' })
  const q = `${days}|${sel.clientsQ}`
  useEffect(() => {
    let dead = false
    apiFetch(promptUrl(days, sel.clientsQ)).then(r => r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))
      .then(d => { if (!dead) setSt({ q, d, err: '' }) })
      .catch(e => { if (!dead) setSt(p => ({ q, d: p.q === q ? p.d : null, err: String(e.message || e) })) })
    return () => { dead = true }
  }, [days, sel.clientsQ, q])
  const d = st.q === q ? st.d : null
  const kind = viewKind(d)
  const cols = kind === 'ready' ? columns(d) : []
  const chart = ['<40', '40-69', '>=70'].map(b => {
    const row = { bucket: BUCKET_LABELS[b] }
    cols.forEach(c => { const x = c.buckets.find(k => k.bucket === b); row[c.label] = x && x.count ? Number(x.median_cost.toFixed(4)) : null })
    return row
  })
  return (
    <section id="prompts" className="glass-card p-5 space-y-3 scroll-mt-20" aria-labelledby="prompt-effect-h" data-testid="prompt-effect">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div>
          <h3 id="prompt-effect-h" className="text-sm font-bold text-gray-200">Prompt effectiveness · {clientTitle(sel.selected, sel.all)}</h3>
          <p className="text-[11px] text-gray-500">What followed each human prompt: cost with its sub-agents, errors, repeats and quick follow-ups</p>
        </div>
        <div className="flex gap-1" role="group" aria-label="Days for prompt effectiveness">
          {DAYS.map(n => (
            <button key={n} type="button" onClick={() => setDays(n)} aria-pressed={days === n}
              className={`px-2.5 py-1 rounded text-[11px] font-mono ${days === n ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{n}d</button>
          ))}
        </div>
      </div>
      <ClientFilter list={sel.list} selected={sel.selected} onChange={sel.setSelected} announce={false} groupLabel="Filter prompts by client" />
      <p className="text-[11px] text-gray-400" data-testid="prompt-honesty">{honesty(d)}</p>
      {kind === 'loading' && <p className="text-xs text-cyan-400 font-mono animate-pulse">{st.err ? `Could not load: ${st.err}` : 'Loading prompt effectiveness…'}</p>}
      {kind === 'unavailable' && <p className="text-xs text-amber-400" role="alert">{d.reason}</p>}
      {kind === 'empty' && <p className="text-xs text-gray-500">{emptyText(d)}</p>}
      {kind === 'ready' && (
        <>
          <p className="text-sm text-white" data-testid="prompt-headline">{headline(d)}</p>
          {coverageNotes(d).map(n => <p key={n.code} className="text-[10px] text-amber-300">{n.text}</p>)}
          <div className="overflow-x-auto">
            <table className="text-xs font-mono w-full">
              <thead>
                <tr className="text-gray-500 text-left border-b border-white/5">
                  <th className="py-1 pr-3 font-normal">Measure</th>
                  {cols.map(c => <th key={c.key} className="pr-3 font-normal text-gray-300" title={c.hint || undefined}>{c.label}{c.hint ? ' *' : ''}</th>)}
                </tr>
              </thead>
              <tbody>
                {cols[0].rows.map((r, i) => (
                  <tr key={r[0]} className={`border-b border-white/5 ${i === cols[0].rows.length - 1 ? 'text-white' : 'text-gray-300'}`}>
                    <th scope="row" className="py-1 pr-3 text-left font-normal text-gray-400">{r[0]}</th>
                    {cols.map(c => <td key={c.key} className="pr-3">{c.rows[i][1]}</td>)}
                  </tr>
                ))}
                <tr className="text-gray-300">
                  <th scope="row" className="py-1 pr-3 text-left font-normal text-gray-400">Clarity score vs waste</th>
                  {cols.map(c => <td key={c.key} className="pr-3">{c.relation}</td>)}
                </tr>
              </tbody>
            </table>
          </div>
          {cols.some(c => c.hint) && <p className="text-[10px] text-gray-500">* {cols.find(c => c.hint).hint}</p>}
          <div style={{ height: 180 }} role="img" aria-label="Median cost per prompt by clarity score band, one bar per client; the table above lists the figures">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chart} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
                <XAxis dataKey="bucket" tick={{ fill: INK.muted, fontSize: 10 }} axisLine={{ stroke: INK.grid }} tickLine={false} />
                <YAxis tick={{ fill: INK.muted, fontSize: 10 }} axisLine={false} tickLine={false} width={44} unit="$" />
                <Tooltip cursor={{ fill: 'rgba(255,255,255,0.04)' }} contentStyle={{ background: '#1a1a19', border: '1px solid rgba(255,255,255,0.10)', fontSize: 11 }} formatter={x => `$${x}`} />
                <Legend wrapperStyle={{ fontSize: 11 }} />
                {cols.map((c, i) => <Bar key={c.key} dataKey={c.label} fill={SERIES[i % SERIES.length]} maxBarSize={28} />)}
              </BarChart>
            </ResponsiveContainer>
          </div>
          <div className="overflow-x-auto">
            <p className="text-[11px] text-gray-400 mb-1">Highest waste index (open the prompt's turn)</p>
            <table className="text-[11px] font-mono w-full">
              <thead><tr className="text-gray-500 text-left"><th className="font-normal pr-3">Prompt</th><th className="font-normal pr-3">Client</th><th className="font-normal pr-3">Cost (est.)</th><th className="font-normal pr-3">Calls</th><th className="font-normal pr-3">Tool errors</th><th className="font-normal pr-3">Rework</th><th className="font-normal pr-3">Clarity</th><th className="font-normal">Waste</th></tr></thead>
              <tbody>
                {worstRows(d).map(w => (
                  <tr key={w.key} className="text-gray-300 border-t border-white/5">
                    <td className="pr-3"><Link to={w.href} aria-label={`Open turn ${w.turn} of run ${String(w.run_id).slice(0, 8)}`} className="text-cyan-300 hover:underline">turn {w.turn}</Link></td>
                    <td className="pr-3">{w.client}</td><td className="pr-3">{w.cost}</td><td className="pr-3">{w.calls}</td>
                    <td className="pr-3">{w.errors}</td><td className="pr-3">{w.rework}</td><td className="pr-3">{w.score}</td><td>{w.waste}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!worstRows(d).length && <p className="text-[11px] text-gray-500">No waste ranking yet: each client needs at least 20 prompts.</p>}
          </div>
        </>
      )}
    </section>
  )
}
