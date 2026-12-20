import { useEffect, useMemo, useState } from 'react'
import InfoTip from './ds/InfoTip'
import { useSearchParams } from 'react-router-dom'
import { apiFetch } from '../api'
import { keepWhileRefreshing } from '../ds/keepWhileRefreshing'
import { clientsFromSearch, clientsToSearch, clientsParam, clientTitle, controlState } from '../ds/clientFilter'
import { RANGES, opsModel, opsQuery, scopeLine, clientRows, DASH } from '../ds/proxyOps'
import ClientFilter from './ClientFilter'

const TONE = { neutral: 'text-white', enforcement: 'text-cyan-300', estimate: 'text-amber-300' }

/* Safety > Operations: how the proxy is doing, one card per question (GET /api/proxy-ops). Unknown is an em dash, a block
   is enforcement (never a failure), estimated figures say "est.". The client selection lives in the URL (?clients=). */
export default function ProxyOpsPanel({ refreshKey = 0 }) {
  const [range, setRange] = useState('24h')
  const [state, setState] = useState({ q: '', d: null, error: '' })
  const [clientList, setClientList] = useState([])
  const [listDown, setListDown] = useState(false)
  const [params, setParams] = useSearchParams()
  const selected = useMemo(() => clientsFromSearch(params.toString()), [params])
  const allClients = clientList.map(c => c.client)
  const clientsQ = clientsParam(selected)
  const ctl = controlState({ unavailable: 0, listDown, selected })
  const setSelected = sel => setParams(new URLSearchParams(clientsToSearch(params.toString(), sel, allClients)))
  const hours = range === '24h' ? 24 : range === '7d' ? 168 : 720

  useEffect(() => {
    let dead = false
    apiFetch(`/api/clients?hours=${hours}`).then(r => {
      if (r.status === 503) { if (!dead) setListDown(true); return null }
      return r.ok ? r.json() : null
    }).then(v => { if (!dead && Array.isArray(v)) { setListDown(false); setClientList(prev => keepWhileRefreshing(prev, v)) } }).catch(() => {})
    return () => { dead = true }
  }, [hours, refreshKey])

  useEffect(() => {
    let dead = false
    const q = clientsQ
    apiFetch(opsQuery(range, q)).then(async r => {
      const body = await r.json().catch(() => null)
      if (dead) return
      if (r.ok && body) setState({ q, d: body, error: '' })
      else setState(prev => ({ q, d: prev.q === q ? prev.d : null, error: `Could not load the operations figures (HTTP ${r.status}).` }))
    }).catch(() => { if (!dead) setState(prev => ({ q, d: prev.q === q ? prev.d : null, error: 'Could not load the operations figures.' })) })
    return () => { dead = true }
  }, [range, clientsQ, refreshKey])

  const d = state.q === clientsQ ? state.d : null  // figures of another selection are never shown under this title
  const cards = opsModel(d)
  return (
    <div className="glass-card p-5 space-y-4" data-testid="proxy-ops">
      <div className="flex items-center justify-between">
        <div>
          <h3 className="text-sm font-bold text-gray-200">Operations<span> · {clientTitle(selected, allClients)}</span></h3>
          <p className="text-[11px] text-gray-500">Each card answers one question. <InfoTip label="About the operations cards">They are not added into one success rate.</InfoTip></p>
        </div>
        <div className="flex gap-1" role="group" aria-label="Time range">
          {RANGES.map(r => (
            <button key={r} type="button" onClick={() => setRange(r)} aria-pressed={range === r}
              className={`px-2.5 py-1 rounded text-[11px] font-mono ${range === r ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{r}</button>
          ))}
        </div>
      </div>
      <ClientFilter list={clientList} selected={selected} onChange={setSelected} disabled={ctl.disabled} note={ctl.note} groupLabel="Filter operations by client" />
      {state.error && <p className="text-[11px] text-amber-400" role="alert">{state.error}</p>}
      {!cards ? <div className="text-xs font-mono text-gray-500 py-6" data-testid="proxy-ops-empty">{state.error ? DASH : 'Loading…'}</div> : (
        <>
          <p className="text-[11px] font-mono text-gray-500" data-testid="proxy-ops-scope">{scopeLine(d, clientsQ)}</p>
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {cards.map(c => (
              <section key={c.id} className="rounded-lg border border-white/10 p-3" data-testid={`ops-${c.id}`} aria-label={c.title}>
                <h4 className="text-xs font-bold text-gray-200">{c.title}</h4>
                <p className="text-[10px] text-gray-500 mb-2">{c.question}</p>
                <div className={`text-2xl font-mono ${TONE[c.tone] || TONE.neutral}`}>{c.headline.value}</div>
                <div className="text-[10px] text-gray-500 mb-2">{c.headline.label}</div>
                <table className="w-full text-[11px] font-mono"><tbody>
                  {c.rows.map(r => (
                    <tr key={r.label} className="border-t border-white/5 text-gray-300">
                      <td className="py-0.5 pr-2 text-gray-400">{r.label}{r.est ? <span className="ml-1 px-1 text-[10px] bg-yellow-500/20 text-yellow-400 rounded">est.</span> : null}</td>
                      <td className="text-right">{r.value}</td>
                    </tr>
                  ))}
                </tbody></table>
                {c.detail && c.detail.length ? (
                  <details className="mt-1 text-[11px] font-mono text-gray-400"><summary className="cursor-pointer">How streams ended</summary>
                    <table className="w-full"><tbody>{c.detail.map(r => <tr key={r.label}><td>{r.label}</td><td className="text-right">{r.value}</td></tr>)}</tbody></table>
                  </details>
                ) : null}
                {c.note ? <p className="text-[10px] text-gray-500 mt-2">{c.note}</p> : null}
                <p className="text-[10px] text-gray-600 mt-1">Basis: {c.basis || DASH}</p>
              </section>
            ))}
          </div>
          <div data-testid="ops-by-client">
            <h4 className="text-xs font-bold text-gray-200 mb-1">Recorded calls by client</h4>
            <table className="text-[11px] font-mono w-full max-w-md"><tbody>
              {clientRows(d).map(c => <tr key={c.client} className="border-t border-white/5 text-gray-300"><td>{c.client || '(unknown)'}</td><td className="text-right">{c.calls}</td></tr>)}
            </tbody></table>
          </div>
        </>
      )}
    </div>
  )
}
