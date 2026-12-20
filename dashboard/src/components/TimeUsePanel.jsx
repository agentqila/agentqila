import { useEffect, useMemo, useRef, useState } from 'react'
import { pollWhileVisible } from '../ds/polling'
import { useSearchParams } from 'react-router-dom'
import { Bar, BarChart, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { apiFetch } from '../api'
import { keepWhileRefreshing } from '../ds/keepWhileRefreshing'
import ClientFilter from './ClientFilter'
import {
  clientsFromSearch, clientsToSearch, clientTitle, readUsage, filterScopeNote, controlState,
} from '../ds/clientFilter'
import {
  TIME_COLORS, IDLE_COPY, shares, gapText, untimedText, headline, dailyHeadline, dailyRequest, runTimeUseUrl, viewState, shouldPoll,
  topSlowest, shareAlt, unpricedText, bucketRows, dailyRows, fmtDur,
} from '../ds/timeUse'

/* Time use: where the wall clock went (model / tools / idle). RunTimeUse sits on the run page beside Run Health;
   DailyTimeUse is the #time section of the spend page. Every figure is the server's; ds/timeUse.js words it. The
   re-cache dollars are an estimate (a priced counterfactual), labelled so. */

const INK = { muted: '#898781', grid: '#2c2c2a' }
const SEGMENTS = [['model', 'Model'], ['tools', 'Tools'], ['idle', 'Idle']]

function ShareBar({ t }) {
  const s = shares(t.model_ms, t.tool_ms, t.idle_ms)
  const ms = { model: t.model_ms, tools: t.tool_ms, idle: t.idle_ms }
  return (
    <div>
      <div className="flex h-3 rounded overflow-hidden gap-px" role="img" aria-label={shareAlt(t)} data-testid="time-use-bar">
        {SEGMENTS.map(([k, label]) => s[k] > 0 && (
          <div key={k} style={{ width: `${s[k]}%`, background: TIME_COLORS[k] }} title={`${label} ${s[k]}% · ${fmtDur(ms[k])}`} />
        ))}
      </div>
      <ul className="flex flex-wrap gap-x-4 gap-y-1 mt-1.5 text-[11px] font-mono text-gray-300">
        {SEGMENTS.map(([k, label]) => (
          <li key={k} className="flex items-center gap-1.5">
            <span aria-hidden="true" className="inline-block w-2.5 h-2.5 rounded-sm" style={{ background: TIME_COLORS[k] }} />
            <span>{label} {s[k]}%</span><span className="text-gray-500">{fmtDur(ms[k])}</span>
          </li>
        ))}
      </ul>
      <p className="text-[10px] text-gray-500 mt-1">Idle = {IDLE_COPY}.</p>
    </div>
  )
}

function Notes({ items }) {
  const shown = items.filter(Boolean)
  return shown.length ? <ul className="text-[11px] text-amber-400 space-y-0.5">{shown.map(x => <li key={x}>{x}</li>)}</ul> : null
}

/* Per run: headline, the stacked bar, idle buckets with total time, expired pauses, top-5 slowest tools. */
export function RunTimeUse({ runId }) {
  const [st, setSt] = useState({ id: null, view: null })
  const [tick, setTick] = useState(0)
  useEffect(() => {
    let dead = false
    const show = (ok, data) => { if (!dead) setSt(prev => ({ id: runId, view: viewState({ clientsQ: '', ok, data, prev: prev.id === runId && prev.view ? prev.view.data : null }) })) }
    readUsage(apiFetch, runTimeUseUrl(runId), '').then(r => show(r.ok, r.data))
    return () => { dead = true }
  }, [runId, tick])
  const v = st.id === runId ? st.view : null
  const poll = shouldPoll(v)
  useEffect(() => {  // a running run is re-read every 15 s; the timer stops once the run has finished
    if (!poll) return undefined
    return pollWhileVisible(() => setTick(n => n + 1), 15000, { immediate: false })  // paused while hidden
  }, [poll, st])
  const t = v && v.data
  const expired = t ? (t.gaps || []).filter(g => g && g.cache_expired) : []
  return (
    <section className="glass-card p-4 space-y-3 mt-4" data-testid="run-time-use" aria-labelledby="run-time-use-h">
      <div className="flex flex-wrap items-center gap-2">
        <h3 id="run-time-use-h" className="text-sm font-bold text-gray-200">Time use</h3>
        {t && t.client_label != null && (
          <span className="px-2 py-0.5 rounded border border-white/10 text-[11px] font-mono text-gray-300" data-testid="time-use-client">Client: {t.client_label}</span>
        )}
        {v && v.status && <span className={`text-[11px] font-mono ${v.status === 'running' ? 'text-cyan-300' : 'text-gray-500'}`} data-testid="time-use-status">{v.status}</span>}
      </div>
      {!v && <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading time use…</p>}
      {v && v.kind !== 'ready' && <p className={`text-xs ${v.kind === 'empty' ? 'text-gray-500' : 'text-amber-400'}`} role={v.kind === 'empty' ? undefined : 'alert'}>
        {v.kind === 'empty' ? 'No timed activity in this run yet.' : v.note}</p>}
      {v && v.kind === 'ready' && t && (
        <>
          <p className="text-sm text-white" data-testid="time-use-headline">{headline(t)}</p>
          <ShareBar t={t} />
          <Notes items={[v.truncated, untimedText(t.untimed_calls), unpricedText(t)]} />
          <div className="grid md:grid-cols-2 gap-4">
            <table className="text-[11px] font-mono w-full" data-testid="time-use-buckets">
              <caption className="text-left text-gray-400 mb-1">Idle pauses by length</caption>
              <thead><tr className="text-gray-500"><th className="text-left font-normal">Pause</th><th className="text-right font-normal">Count</th><th className="text-right font-normal">Total time</th></tr></thead>
              <tbody>{bucketRows(t.buckets).map(b => (
                <tr key={b.bucket} className="text-gray-300"><td>{b.bucket}</td><td className="text-right">{b.gaps}</td><td className="text-right">{b.time}</td></tr>
              ))}</tbody>
            </table>
            <table className="text-[11px] font-mono w-full" data-testid="time-use-slowest">
              <caption className="text-left text-gray-400 mb-1">Slowest tools (waiting time)</caption>
              <thead><tr className="text-gray-500"><th className="text-left font-normal">Tool</th><th className="text-right font-normal">Calls</th><th className="text-right font-normal">Waiting</th></tr></thead>
              <tbody>{topSlowest(t.slowest).map(s => (
                <tr key={s.label} className="text-gray-300"><td className="truncate max-w-[14rem]" title={s.label}>{s.label}</td><td className="text-right">{s.spans}</td><td className="text-right">{fmtDur(s.ms)}</td></tr>
              ))}</tbody>
            </table>
          </div>
          {expired.length > 0 && (
            <div data-testid="time-use-expired">
              <p className="text-[11px] text-gray-400 mb-1">Pauses that outlived the prompt cache (re-cache cost estimated)</p>
              <ul className="text-[11px] font-mono text-gray-300 space-y-0.5">
                {expired.map(g => <li key={g.start_ms}>{fmtDur(g.ms)} pause · {gapText(g)}</li>)}
              </ul>
            </div>
          )}
        </>
      )}
    </section>
  )
}

const DAYS = [7, 14, 30]

/* Per day on the spend page (#time): the shared client filter (URL ?clients=), stacked model/tools/idle bars. */
export function DailyTimeUse({ refreshKey, alsoFiltered = [] }) {
  const [days, setDays] = useState(7)
  const [params, setParams] = useSearchParams()
  const [clientList, setClientList] = useState([])
  const [unavailable, setUnavailable] = useState(0)
  const [listDown, setListDown] = useState(false)
  const [st, setSt] = useState({ q: null, view: null })
  const selected = useMemo(() => clientsFromSearch(params.toString()), [params])
  const allClients = clientList.map(c => c.client)
  const active = unavailable ? [] : selected
  const req = dailyRequest(days, active, clientList)  // the one request path (tested in timeUse.test.js)
  const { filtered, clientsQ } = req
  const ctl = controlState({ unavailable, listDown, selected: active })
  const setSelected = sel => { setParams(new URLSearchParams(clientsToSearch(params.toString(), sel, allClients))) }

  // This row keeps its own client list: its counts are for the days window, the spend panel's for its hours window.
  // Both rows read and write the same URL ?clients=, so they cannot race on the selection.
  useEffect(() => {
    let dead = false
    apiFetch(`/api/clients?days=${days}`).then(r => {
      if (r.status === 503) { if (!dead) setListDown(true); return null }
      return r.ok ? r.json() : null
    }).then(v => { if (!dead && Array.isArray(v)) { setListDown(false); setClientList(prev => keepWhileRefreshing(prev, v)) } }).catch(() => {})
    return () => { dead = true }
  }, [days, refreshKey])

  useEffect(() => {
    let dead = false
    const q = `${days}|${clientsQ}`
    readUsage(apiFetch, req.base, clientsQ).then(r => {
      if (dead) return
      if (r.fellBack) { setUnavailable(503); return }  // sticky; the next pass reads all clients
      setSt(prev => ({ q, view: viewState({ clientsQ, ok: r.ok, data: r.data, prev: prev.q === q && prev.view ? prev.view.data : null }) }))
    })
    return () => { dead = true }
  }, [days, clientsQ, refreshKey])

  const v = st.q === `${days}|${clientsQ}` ? st.view : null
  const ready = !!(v && v.kind)
  const scrolled = useRef(false)
  useEffect(() => {  // /...#time lands on this section once, when it first has content (the router does not scroll to hashes)
    if (!ready || scrolled.current) return
    scrolled.current = true
    if (typeof window !== 'undefined' && window.location.hash === '#time') document.getElementById('time')?.scrollIntoView({ block: 'start' })
  }, [ready])  // another selection's figures never show under this title
  const d = v && v.data
  const rows = d && v.kind === 'ready' ? dailyRows(d.days) : []
  return (
    <section id="time" className="glass-card p-5 space-y-3 scroll-mt-20" data-testid="cost-time-use" aria-labelledby="cost-time-use-h">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div>
          <h3 id="cost-time-use-h" className="text-sm font-bold text-gray-200">Time use per day · {clientTitle(active, allClients)}</h3>
          <p className="text-[11px] text-gray-500">Model, tools and idle time of the day's runs (UTC days); re-cache dollars are estimated</p>
        </div>
        <div className="flex gap-1" role="group" aria-label="Days">
          {DAYS.map(n => (
            <button key={n} type="button" onClick={() => setDays(n)} aria-pressed={days === n}
              className={`px-2.5 py-1 rounded text-[11px] font-mono ${days === n ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{n}d</button>
          ))}
        </div>
      </div>
      <div>
        <ClientFilter list={clientList} selected={active} onChange={setSelected} disabled={ctl.disabled} note={ctl.note} announce={false} groupLabel="Filter time use by client" />
        {filtered && <p className="text-[11px] text-gray-500 mt-1">{filterScopeNote(alsoFiltered)}</p>}
      </div>
      {!v && <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading time use…</p>}
      {v && v.kind !== 'ready' && <p className={`text-xs ${v.kind === 'empty' ? 'text-gray-500' : 'text-amber-400'}`} role={v.kind === 'empty' ? undefined : 'alert'}>
        {v.kind === 'empty' ? `No runs with timed activity in the last ${days} days.` : v.note}</p>}
      {v && v.kind === 'ready' && (
        <>
          <p className="text-sm text-white" data-testid="cost-time-use-headline">{dailyHeadline(d.days, days)}</p>
          <Notes items={[v.truncated, unpricedText(d)]} />
          <div style={{ height: 220 }} role="img" aria-label={`Daily minutes of model, tools and idle time over the last ${days} days; the table below lists the figures`}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={rows} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
                <XAxis dataKey="day" tick={{ fill: INK.muted, fontSize: 10 }} axisLine={{ stroke: INK.grid }} tickLine={false} />
                <YAxis tick={{ fill: INK.muted, fontSize: 10 }} axisLine={false} tickLine={false} width={40} unit="m" />
                <Tooltip cursor={{ fill: 'rgba(255,255,255,0.04)' }} contentStyle={{ background: '#1a1a19', border: '1px solid rgba(255,255,255,0.10)', fontSize: 11 }} formatter={x => `${x} min`} />
                <Legend wrapperStyle={{ fontSize: 11 }} />
                {SEGMENTS.map(([k, label]) => <Bar key={k} dataKey={label} stackId="t" fill={TIME_COLORS[k]} maxBarSize={28} />)}
              </BarChart>
            </ResponsiveContainer>
          </div>
          <p className="text-[10px] text-gray-500">Idle = {IDLE_COPY}.</p>
          <details>
            <summary className="text-[11px] text-gray-400 cursor-pointer">Table view</summary>
            <table className="text-[11px] font-mono w-full mt-1" data-testid="cost-time-use-table">
              <thead><tr className="text-gray-500"><th className="text-left font-normal">Day</th><th className="text-right font-normal">Model</th><th className="text-right font-normal">Tools</th><th className="text-right font-normal">Idle</th><th className="text-right font-normal">Pauses</th><th className="text-right font-normal">Re-cache (est.)</th></tr></thead>
              <tbody>{d.days.map(x => (
                <tr key={x.day} className="text-gray-300"><td>{x.day}</td><td className="text-right">{fmtDur(x.model_ms)}</td><td className="text-right">{fmtDur(x.tool_ms)}</td>
                  <td className="text-right">{fmtDur(x.idle_ms)}</td><td className="text-right">{x.gap_count || 0}</td><td className="text-right">≈${(Number(x.recache_usd) || 0).toFixed(2)} estimated</td></tr>
              ))}</tbody>
            </table>
          </details>
        </>
      )}
    </section>
  )
}

export default RunTimeUse
