import { useState, useEffect, useMemo } from 'react'
import InfoTip from './ds/InfoTip'
import { useSearchParams } from 'react-router-dom'
import { ReadinessSpendLine } from './ds/Readiness'
import { apiFetch } from '../api'
import { keepWhileRefreshing } from '../ds/keepWhileRefreshing'
import Guide from './ds/Guide'
import { useStore } from '../store'
import Alert from './ds/Alert'
import { modelRows } from '../ds/modelTable'
import ClientFilter from './ClientFilter'
import SpendScopeNote from './ds/SpendScopeNote'
import TimeBasis, { TimeBasisHelp, TimeBasisHelpPanel } from './ds/TimeBasis'
import { helpText } from '../ds/thinkingTime'
import { clientsFromSearch, clientsToSearch, clientsParam, clientTitle, usageView, readUsage, filterScopeNote, controlState } from '../ds/clientFilter'
import { AreaChart, Area, XAxis, YAxis, Tooltip, ResponsiveContainer } from 'recharts'

const SAVINGS_TONE = { good: 'text-green-400', warn: 'text-amber-400', neutral: 'text-gray-400' }
const RANGES = [{ label: '24h', hours: 24 }, { label: '7d', hours: 168 }, { label: '30d', hours: 720 }]
// Always to the cent, so this panel and the Overview tiles show the same figure.
const usd = v => `$${(v || 0).toFixed(2)}`
const tok = v => (v || 0) >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : (v || 0) >= 1e3 ? `${(v / 1e3).toFixed(0)}K` : `${v || 0}`

// Real LLM spend from the provider's own usage numbers. For agents that resend
// the whole conversation every turn, prompt caching is where most money is saved.
// `alsoFiltered`: other figures on the hosting page that follow the same ?clients= (named in the scope note).
// `follow`: the client ids a hosting page already filters by (the Runs page's Client select); when given and not empty they ARE the
// selection, and the chips give way to a line saying so, so one page never shows two client selections.
// `windowHours`: the range of the hosting page (the Overview's 24h/7d/30d). When given it IS the range: the panel's own buttons
// give way to a line saying so, so the tiles above and this panel always cover the same window.
export default function LlmSpendPanel({ refreshKey, alsoFiltered = [], follow, windowHours }) {
  const isAdmin = useStore(st => st.user && st.user.role === 'admin')
  const [ownHours, setHours] = useState(24)
  const pageRange = Number.isFinite(windowHours) && windowHours > 0
  const hours = pageRange ? windowHours : ownHours
  const [dState, setD] = useState({ q: '', v: null, note: '' })
  const [health, setHealth] = useState(null)
  const [ask, setAsk] = useState(null)
  const [params, setParams] = useSearchParams()
  const [clientList, setClientList] = useState([])
  const [unavailable, setUnavailable] = useState(0)  // sticky: /api/llm-usage said the filter is unavailable (older core)
  const [help, setHelp] = useState(false)  // the Thinking column's inline help
  const [listDown, setListDown] = useState(false)     // transient: /api/clients failed; retried on the next refresh
  const following = Array.isArray(follow) && follow.length > 0
  const selected = useMemo(() => (following ? follow : clientsFromSearch(params.toString())), [params, following, follow && follow.join(',')])  // eslint-disable-line react-hooks/exhaustive-deps -- the joined ids are the key
  const allClients = clientList.map(c => c.client)
  const active = unavailable ? [] : selected
  const clientsQ = clientsParam(active)
  const filtered = active.length > 0 && !(allClients.length > 0 && allClients.every(c => active.includes(c)))
  const ctl = controlState({ unavailable, listDown, selected: active })
  const setSelected = sel => { setParams(new URLSearchParams(clientsToSearch(params.toString(), sel, allClients))) }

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
    const show = (ok, data) => { if (!dead) setD(prev => { const r = usageView({ clientsQ: q, ok, data, prev: prev.q === q ? prev.v : null }); return r.data === prev.v && prev.q === q && r.note === prev.note ? prev : { q, v: r.data, note: r.note } }) }
    readUsage(apiFetch, `/api/llm-usage?hours=${hours}`, q).then(r => {
      if (r.fellBack) { if (!dead) setUnavailable(503); return }  // sticky; the next pass fetches without clients
      show(r.ok, r.data)
    })
    return () => { dead = true }
  }, [hours, refreshKey, clientsQ])

  // Health and ask-first cannot be filtered by client, so only the window and the refresh tick refetch them.
  useEffect(() => {
    let dead = false
    const keep = set => v => { if (!dead) set(prev => keepWhileRefreshing(prev, v)) }
    apiFetch(`/api/llm-usage/cache-health?hours=${hours}`).then(r => r.ok ? r.json() : null).then(keep(setHealth)).catch(() => {})
    apiFetch(`/api/ask-first?hours=${hours}`).then(r => r.ok ? r.json() : null).then(keep(setAsk)).catch(() => {})
    return () => { dead = true }
  }, [hours, refreshKey])
  const convs = health?.conversations || []
  // The server lists only the worst conversations; its totals cover all of them (older servers list every one: sum them)
  const missCount = health && Number.isFinite(health.misses) ? health.misses : convs.reduce((s, c) => s + c.misses, 0)
  const missCost = health && Number.isFinite(health.miss_cost) ? health.miss_cost : convs.reduce((s, c) => s + c.miss_cost, 0)

  const d = dState.q === clientsQ ? dState.v : null  // figures of another selection are never shown under this title
  const t = d?.totals
  const empty = !t || !t.requests
  const series = (d?.hourly || []).map(h => ({
    hour: new Date(h.hour).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit' }),
    'Cache read': h.cache_read, 'Cache write': h.cache_write, 'Uncached': h.uncached_input,
  }))

  return (
    <div className="glass-card p-5">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h3 className="text-sm font-bold text-gray-200">LLM spend<span> · {clientTitle(active, allClients)}</span></h3>
          <p className="cc-text-label text-gray-500">Actual cost from Anthropic usage, including prompt cache</p>
        </div>
        {pageRange
          ? <span className="cc-text-label font-mono text-gray-400" data-testid="spend-follows-window">{(RANGES.find(r => r.hours === hours) || { label: `${hours}h` }).label} · follows the page range</span>
          : <div className="flex gap-1" role="group" aria-label="Time range">
            {RANGES.map(r => (
              <button key={r.hours} onClick={() => setHours(r.hours)} aria-pressed={hours === r.hours}
                className={`px-2.5 py-1 rounded cc-text-label font-mono ${hours === r.hours ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>
                {r.label}
              </button>
            ))}
          </div>}
      </div>

      <div className="mb-3">
        <SpendScopeNote className="cc-text-label text-gray-400 mb-1" />
        {following
          ? <p className="cc-text-label text-gray-300" data-testid="spend-follows-client">Client: {clientTitle(active, allClients)}, from the Client select of this page.</p>
          : <ClientFilter list={clientList} selected={active} onChange={setSelected} disabled={ctl.disabled} note={ctl.note} />}
        {filtered && <p className="cc-text-label text-gray-500 mt-1">{filterScopeNote(alsoFiltered)}</p>}
        {dState.q === clientsQ && dState.note && <p className="cc-text-label text-amber-400 mt-1" role="alert">{dState.note}</p>}
      </div>

      <Guide answers="Where do tokens and money go?" watch="one model above 60% of spend" healthy={missCount === 0} action={{ label: 'Open Budgets', to: '/admin/budgets' }} allowed={!!isAdmin} denyReason="Needs the admin role" className="mb-3" />

      {missCount > 0 && (
        <Alert tone="warn" className="mb-4" title={`${missCount} cache miss${missCount === 1 ? '' : 'es'} cost ${usd(missCost)}${filtered ? ' · Not filtered by client' : ''}`}
          action={<a href="/runs" className="text-amber-200 underline hover:text-white">Open the marked runs</a>}>
          The runs marked ⚠ show where it happened. <InfoTip label="About cache misses">The cached prompt was not reused, so those tokens were billed at the full input price.</InfoTip>
        </Alert>
      )}

      {(ask?.counts?.would_ask || ask?.counts?.asked) > 0 && (
        <Alert tone="info" className="mb-4"
          title={(filtered ? 'Not filtered by client: ' : '') + (ask.counts.asked ? `Ask-first asked for clarification on ${ask.counts.asked} request(s)`
            : `Ask-first (shadow): ${ask.counts.would_ask} request(s) would have asked for clarification`)}
          action={<a href="/runs" className="text-sky-200 underline hover:text-white">Open the marked runs</a>}>
          The runs marked ? show which ones. <InfoTip label="About ask-first">Vague requests are the likeliest to waste tokens.</InfoTip>
        </Alert>
      )}

      <ReadinessSpendLine hours={hours} filtered={filtered} />

      {empty ? (
        <div className="h-24 flex items-center justify-center text-gray-600 text-xs font-mono">
          {filtered ? <>No calls from the selected clients in this window</> : <>No LLM calls recorded in this window yet</>}
        </div>
      ) : (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-5 gap-4 mb-4 items-stretch" data-testid="llm-spend-stats">
            <Stat label="Spent · in window" value={(t.cost_approximate ? '≈' : '') + usd(t.cost)} sub={`${t.requests.toLocaleString()} calls${t.unpriced_requests ? ` · ${t.unpriced_requests} unpriced` : ''}`} color="text-gray-100" />
            <Stat label="Without cache" value={usd(t.cost_without_cache)} sub="same calls, no cache" color="text-gray-400" />
            <Stat label="Saved by cache" value={usd(t.cache_savings)}
              sub={`${Math.round(t.cost_without_cache ? t.cache_savings / t.cost_without_cache * 100 : 0)}% of spend`}
              color={t.cache_savings >= 0 ? 'text-green-400' : 'text-red-400'} />
            <Stat label="Cache hit rate" value={`${Math.round(t.cache_hit_rate * 100)}%`}
              sub={`${tok(t.cache_read_tokens)} of ${tok(t.input_tokens + t.cache_read_tokens + t.cache_write_tokens)} input`}
              color="text-cyan-400" />
            <Stat label="AQ request shrink" value={`${(t.cc_request_reduction * 100).toFixed(1)}%`}
              sub="request bytes removed by AQ" color="text-purple-400" />
          </div>

          {series.length > 1 && (
            <div className="h-40" aria-label="Input tokens per hour by cache status">
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={series}>
                  <XAxis dataKey="hour" tick={{ fontSize: 10, fill: '#6b7280' }} />
                  <YAxis tickFormatter={tok} tick={{ fontSize: 10, fill: '#6b7280' }} width={45} />
                  <Tooltip formatter={v => tok(v)} contentStyle={{ background: '#111827', border: '1px solid #374151', fontSize: 11 }} />
                  <Area isAnimationActive={false} type="monotone" dataKey="Cache read" stackId="1" stroke="#22c55e" fill="rgba(34,197,94,0.25)" />
                  <Area isAnimationActive={false} type="monotone" dataKey="Cache write" stackId="1" stroke="#eab308" fill="rgba(234,179,8,0.25)" />
                  <Area isAnimationActive={false} type="monotone" dataKey="Uncached" stackId="1" stroke="#ef4444" fill="rgba(239,68,68,0.25)" />
                </AreaChart>
              </ResponsiveContainer>
            </div>
          )}

          {d.models.length > 1 && (
            <div className="mt-3 overflow-x-auto">
              <TimeBasisHelpPanel id="model-thinking-help" open={help} text={helpText(['thinking'])} />
              <table className="w-full min-w-[860px] cc-text-label font-mono">
                <thead className="text-gray-500"><tr>
                  <th className="text-left font-normal">Model</th><th className="text-right font-normal">Calls</th>
                  <th className="text-right font-normal">Spent</th><th className="text-right font-normal">Share</th>
                  <th className="text-right font-normal">Avg/call</th><th className="text-right font-normal">Cache hit</th>
                  <th className="text-right font-normal">Tokens in/out/cache r/w</th>
                  <th className="text-right font-normal">p50 / p95</th><th className="text-right font-normal whitespace-nowrap">Thinking<TimeBasisHelp open={help} onToggle={() => setHelp(h => !h)} controls="model-thinking-help" /></th><th className="text-right font-normal">Saved by cache</th>
                </tr></thead>
                <tbody>{modelRows(d.models).map(r => (
                  <tr key={r.key} className="text-gray-300">
                    <td>{r.model}</td><td className="text-right">{r.calls}</td>
                    <td className={`text-right ${r.unpriced ? 'text-amber-400' : ''}`} title={r.spentTitle || undefined}>
                      {r.spent}
                      {r.partlyUnpriced && <span className="block cc-text-label text-amber-400">{r.partlyUnpriced}</span>}
                    </td>
                    <td className="text-right" title={r.spentTitle || undefined}>{r.share}
                      {r.flag && <><span className="text-amber-400" role="img" aria-label={r.flag}> ⚑</span><span className="sr-only">{r.flagSr}</span></>}
                    </td>
                    <td className="text-right">{r.avgCost}</td><td className="text-right">{r.hitRate}</td>
                    <td className="text-right" title={r.tokens.title}>{r.tokens.input} / {r.tokens.output} / {r.tokens.cacheRead} / {r.tokens.cacheWrite}</td>
                    <td className="text-right">{r.latency}</td>
                    <td className="text-right whitespace-nowrap"><TimeBasis cell={r.thinking} hint={r.thinkingSpeed} /></td>
                    <td className={`text-right ${SAVINGS_TONE[r.savingsTone]}`}>
                      {r.savings}
                      {r.savingsNote && (
                        <details className="cc-text-label text-gray-500">
                          <summary className="cursor-pointer"><span role="img" aria-label={r.savingsNote}>?</span><span className="sr-only">{r.savingsSr}</span> why</summary>
                          {r.savingsNote}
                        </details>
                      )}
                    </td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  )
}

/* The same slots, in the same order, as the Overview's figure tiles (components/ds/StatTile): label on top, the value on
   a shared line, the sub line below (wraps inside the cell). */
function Stat({ label, value, sub, color }) {
  return (
    <div className="flex flex-col min-w-0" data-testid="llm-stat">
      <div className="cc-text-label uppercase tracking-wider text-gray-500 font-mono min-h-[1.25rem] break-words" data-slot="label">{label}</div>
      <div className={`text-2xl font-black font-mono tabular-nums mt-1 break-words ${color}`} data-slot="value">{value}</div>
      <div className="cc-text-label text-gray-500 font-mono mt-0.5 break-words flex-1" data-slot="sub">{sub}</div>
    </div>
  )
}
