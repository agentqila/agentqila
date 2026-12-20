import React, { useEffect, useState } from 'react'
import InfoTip from '../ds/InfoTip'
import { AreaChart, Area, XAxis, YAxis, Tooltip, ResponsiveContainer, ReferenceLine } from 'recharts'
import { useStore } from '../../store'
import { arr, num, fmtTokens, fmtUsd, fetchJson, errText, severityStyle } from '../../runsShared'
import { COMPRESSION_USD_NOTE } from '../../tokenKinds'
import {
  CC_CONTENT, CC_CONTENT_NOTE, PARTIAL_NOTE, LLM_COLORS, fillGauge, fmtFill, trendPoints, recentRequests,
  requestOptions, requestNumber, savingsOf, strategyRows, shareSegments, fmtRate, fmtApproxUsd, causeRows,
  advisorRule, fmtAge, pieceLabel,
} from '../../contextTab'
import { SimulationLab, WhatIf } from '../context/SimulationLab'
import RunContextQuality from './RunContextQuality'

/* Run page → Context tab (GET /api/runs/{id}/context, computed by cc_analytics::context).
   A and E are LLM tokens (what reached the model); B, C and D are AQ content (AQ's size estimate of the pieces
   it handled). They are never added together. */

function Section({ id, title, unit, note, children }) {
  return (
    <section className="glass-card p-4 space-y-3" aria-labelledby={`ctx-${id}`}>
      <div className="flex flex-wrap items-baseline gap-2">
        <h3 id={`ctx-${id}`} className="text-sm font-bold text-white">{id}. {title}</h3>
        <span className="text-[10px] font-mono uppercase tracking-wider text-gray-500" title={unit === CC_CONTENT ? CC_CONTENT_NOTE : 'Tokens the model provider billed'}>{unit}</span>
      </div>
      {note ? <div className="text-[11px] text-gray-500 font-mono">{note}</div> : null}
      {children}
    </section>
  )
}

function Stat({ label, value, sub, title }) {
  return (
    <div className="glass-card p-4" title={title}>
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{label}</div>
      <div className="text-xl font-bold text-white mt-1 font-mono">{value}</div>
      {sub ? <div className="text-[10px] text-gray-500 mt-1 font-mono">{sub}</div> : null}
    </div>
  )
}

function FillBar({ label, fill, n }) {
  const g = fillGauge(fill)
  return (
    <div>
      <div className="flex justify-between text-[11px] font-mono">
        <span className="text-gray-400">{label}{n ? ` · request #${n}` : ''}</span>
        <span className={g && g.over ? 'text-yellow-400' : 'text-gray-200'}>{fmtFill(fill)}</span>
      </div>
      {g && g.pct != null ? (
        <div className="h-1.5 rounded bg-white/5 overflow-hidden mt-1" aria-hidden="true">
          <div className="h-full" style={{ width: `${g.bar}%`, background: LLM_COLORS.cache_read }} />
        </div>
      ) : null}
    </div>
  )
}

const th = 'text-left py-1.5 px-2 text-[10px] text-gray-500 uppercase tracking-wider font-mono'
const td = 'py-1.5 px-2 font-mono text-[11px] text-gray-300'
const tdr = `${td} text-right`

function Table({ head, children, empty }) {
  return (
    <div className="overflow-auto">
      <table className="w-full">
        <thead><tr className="border-b border-white/10">{head.map((h, i) => <th key={i} className={i ? `${th} text-right` : th}>{h}</th>)}</tr></thead>
        <tbody>{children}</tbody>
      </table>
      {empty ? <div className="text-[11px] text-gray-600 font-mono py-2">{empty}</div> : null}
    </div>
  )
}

function Shares({ bySource }) {
  const seg = shareSegments(bySource)
  if (!seg.length) return <div className="text-[11px] text-gray-600 font-mono">No pieces recorded.</div>
  return (
    <div>
      <div className="flex h-6 rounded overflow-hidden gap-[2px]" role="img" aria-label="Share of AQ content by source">
        {seg.map((s) => <div key={s.key} title={`${s.label}: ${fmtTokens(s.content)} (${s.pct}%)`} style={{ flex: s.content, background: s.color }} />)}
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1 mt-2">
        {seg.slice(0, 10).map((s) => (
          <span key={s.key} className="flex items-center gap-1.5 text-[11px] font-mono text-gray-400">
            <span className="w-2.5 h-2.5 rounded-sm" style={{ background: s.color }} />{s.label}
            <span className="text-gray-500">{fmtTokens(s.content)} · {s.pct}%</span>
          </span>
        ))}
        {seg.length > 10 ? <span className="text-[11px] font-mono text-gray-600">+{seg.length - 10} more</span> : null}
      </div>
    </div>
  )
}

function Trend({ series, peak, windowSize }) {
  const pts = trendPoints(series, 400, peak ? peak.index : null)
  if (!pts.length) return null
  return (
    <div className="h-44" role="img" aria-label="Total input per request">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={pts} margin={{ top: 6, right: 8, bottom: 0, left: 0 }}>
          <XAxis dataKey="n" tick={{ fontSize: 9, fill: '#6b7280' }} />
          <YAxis tickFormatter={fmtTokens} tick={{ fontSize: 9, fill: '#6b7280' }} width={44} />
          <Tooltip contentStyle={{ background: 'rgba(0,0,0,0.9)', border: '1px solid rgba(255,255,255,0.1)', fontSize: 10 }}
            labelFormatter={(n) => `request #${n}`}
            formatter={(v, _k, item) => [`${fmtTokens(v)}${item.payload.pct != null ? ` (${item.payload.pct}%)` : ''}${item.payload.compaction ? ' · after compaction' : ''}`, 'total input']} />
          {windowSize ? <ReferenceLine y={windowSize} stroke="#898781" strokeDasharray="3 3" label={{ value: 'window', fontSize: 9, fill: '#898781', position: 'insideTopRight' }} /> : null}
          {pts.filter((p) => p.compaction).map((p) => <ReferenceLine key={`c${p.n}`} x={p.n} stroke={LLM_COLORS.cache_write} strokeDasharray="2 2" />)}
          {peak ? <ReferenceLine x={peak.index + 1} stroke="#d03b3b" strokeDasharray="2 2" /> : null}
          <Area type="monotone" dataKey="total" stroke={LLM_COLORS.cache_read} fill={LLM_COLORS.cache_read} fillOpacity={0.15} isAnimationActive={false} />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  )
}

export default function RunContextTab({ runId, run, cacheHealth }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [requestId, setRequestId] = useState('')
  const [state, setState] = useState({ key: null, data: null, error: null })
  const [advisor, setAdvisor] = useState({ data: null, error: null })
  const key = `${runId}|${requestId}`

  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/context${requestId ? `?request_id=${requestId}` : ''}`)
      .then((d) => { if (!dead) setState({ key, data: d, error: null }) })
      .catch((e) => { if (!dead) setState((cur) => ({ key, data: cur.key === key ? cur.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, requestId, debounced])

  useEffect(() => {  // repeated reads come from the Advisor's rule 6 (transcript handoffs), fetched once
    let dead = false
    fetchJson(`/api/runs/${runId}/advisor`)
      .then((d) => { if (!dead) setAdvisor({ data: d, error: null }) })
      .catch((e) => { if (!dead) setAdvisor({ data: null, error: errText(e) }) })
    return () => { dead = true }
  }, [runId])

  const d = state.key === key ? state.data : null
  if (!d && state.error) return <div className="text-xs text-red-400 font-mono">Could not load context analytics: {state.error}</div>
  if (!d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading context…</div>
  return <ContextView d={d} run={run} cacheHealth={cacheHealth} advisor={advisor} requestId={requestId}
    setRequestId={setRequestId} refreshError={state.error} />
}

/* The tab body for one payload (no fetching; rendered server-side in the smoke check). */
export function ContextView({ d, run, cacheHealth, advisor, requestId, setRequestId, refreshError }) {
  const a = d.model_input || {}
  const series = arr(a.series)
  const dist = d.distinct || {}
  const prompt = d.prompt || {}
  const waste = d.waste || {}
  const sav = savingsOf(run)
  const health = cacheHealth || {}
  const reads = advisorRule(advisor.data, 'repeated_reads')
  const shownN = requestNumber(series, prompt.request_id)
  const canView = !!d.can_view_content
  const noTelemetry = !num(dist.pieces)
  const windowSize = a.latest ? a.latest.window : null
  const storedPieces = arr(prompt.largest).filter((p) => p.stored)

  return (
    <div className="space-y-4">
      <div className="text-[11px] text-gray-500 font-mono">
        Fill, prompt, duplicates and cache: this run's own conversation (its subagents have their own contexts).
        Compression: this run and its subagents, as on Overview.
        {refreshError ? <span className="text-red-400"> · Refresh failed: {refreshError}</span> : null}
      </div>
      {noTelemetry ? <div className="glass-card p-3 text-xs text-gray-500 font-mono">No context telemetry recorded for this run.</div> : null}
      {d.truncated && (d.truncated.pieces || d.truncated.requests) ? (
        <div className="text-[11px] text-amber-300 font-mono">Very large run: only the first {d.truncated.pieces ? 'distinct pieces' : 'requests'} up to the read limit are counted.</div>
      ) : null}

      <RunContextQuality d={d} run={run} runId={run && run.run_id ? run.run_id : d.run_id} />

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Stat label="Distinct AQ content" value={fmtTokens(dist.content)} title={CC_CONTENT_NOTE}
          sub={`${num(dist.pieces).toLocaleString()} pieces, each counted once · ${fmtTokens(dist.sent_content)} if every re-send were counted · incl. subagents ${fmtTokens(d.family && d.family.content)}`} />
        <Stat label="Context fill now" value={a.latest && a.latest.pct != null ? `${a.latest.pct}%` : fmtFill(a.latest)}
          sub={a.latest ? `${fmtTokens(a.latest.tokens)} LLM tokens · request #${a.latest.index + 1}` : 'No LLM call recorded'} />
        <Stat label="Peak fill" value={a.peak && a.peak.pct != null ? `${a.peak.pct}%` : fmtFill(a.peak)}
          sub={a.peak ? `request #${a.peak.index + 1} · ${arr(a.compactions).length} compaction(s)` : '—'} />
        <Stat label="AQ removed" value={`${fmtTokens(sav.tokens)} ${CC_CONTENT}`} title={COMPRESSION_USD_NOTE}
          sub={`${fmtApproxUsd(sav.usd)} · incl. subagents, as on Overview`} />
      </div>

      <Section id="A" title="What reached the model" unit="LLM tokens"
        note="Total input = uncached + cache read + cache write; output is never added to it. Dashed lines: compactions (amber), the peak (red), the window (grey).">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <FillBar label="Latest" fill={a.latest} n={a.latest ? a.latest.index + 1 : null} />
          <FillBar label="Peak" fill={a.peak} n={a.peak ? a.peak.index + 1 : null} />
        </div>
        <Trend series={series} peak={a.peak} windowSize={windowSize} />
        {arr(a.compactions).length ? (
          <div className="text-[11px] font-mono text-gray-400">
            Compactions: {arr(a.compactions).map((c) => `#${c.index + 1} (${fmtTokens(c.before)} → ${fmtTokens(c.after)})`).join(' · ')}
          </div>
        ) : null}
        <Table head={['Request', 'Uncached', 'Cache read', 'Cache write 5m', 'Cache write 1h', 'Output', 'Total input', 'Fill']}
          empty={series.length ? '' : 'No LLM call recorded for this run.'}>
          {recentRequests(series, 8).map((r) => (
            <tr key={r.n} className="border-b border-white/5">
              <td className={td}>#{r.n}{r.compaction ? ' · after compaction' : ''}</td>
              <td className={tdr}>{fmtTokens(r.input)}</td><td className={tdr}>{fmtTokens(r.cache_read)}</td>
              <td className={tdr}>{fmtTokens(r.cache_write_5m)}</td><td className={tdr}>{fmtTokens(r.cache_write_1h)}</td>
              <td className={tdr}>{fmtTokens(r.output)}</td><td className={tdr}>{fmtTokens(r.total_input)}</td>
              <td className={tdr}>{r.pct != null ? `${r.pct}%` : '—'}</td>
            </tr>
          ))}
        </Table>
        {a.totals && a.totals.requests ? (
          <div className="text-[11px] font-mono text-gray-500">
            {a.totals.requests.toLocaleString()} requests · uncached {fmtTokens(a.totals.input)} · cache read {fmtTokens(a.totals.cache_read)} · cache write {fmtTokens(a.totals.cache_write_5m + a.totals.cache_write_1h)} (5m {fmtTokens(a.totals.cache_write_5m)} / 1h {fmtTokens(a.totals.cache_write_1h)}) · output {fmtTokens(a.totals.output)}
          </div>
        ) : null}
      </Section>

      <Section id="B" title="What is in the prompt" unit={CC_CONTENT} note={PARTIAL_NOTE}>
        <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono text-gray-400">
          <label htmlFor="ctx-request">Request</label>
          <select id="ctx-request" value={requestId} onChange={(e) => setRequestId(e.target.value)}
            className="bg-black/40 border border-white/10 rounded px-2 py-1 text-[11px] text-gray-300 font-mono">
            <option value="">Recent request with the most pieces{shownN && !requestId ? ` (#${shownN})` : ''}</option>
            {requestOptions(series).map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
          {d.request_found ? <span>{num(prompt.pieces).toLocaleString()} pieces · {fmtTokens(prompt.content)} {CC_CONTENT}{shownN ? ` · request #${shownN}` : ''}</span>
            : <span className="text-gray-500">No telemetry recorded for this request.</span>}
        </div>
        <Shares bySource={prompt.by_source} />
        <Table head={['Largest pieces', CC_CONTENT, 'After AQ', 'Copies', 'Age', '']} empty={arr(prompt.largest).length ? '' : 'No pieces.'}>
          {arr(prompt.largest).map((p, i) => (
            <tr key={i} className="border-b border-white/5">
              <td className={td}>{pieceLabel(p)}</td><td className={tdr}>{fmtTokens(p.content)}</td><td className={tdr}>{fmtTokens(p.after)}</td>
              <td className={tdr}>{p.count}</td><td className={tdr}>{fmtAge(p)}</td>
              <td className={tdr}><WhatIf packetId={p.packet_id} stored={p.stored} canView={canView} /></td>
            </tr>
          ))}
        </Table>
      </Section>

      <Section id="C" title="What AQ removed and why" unit={CC_CONTENT}
        note="The total is the Overview's (cc_runs, this run and its subagents). The split by strategy comes from the traced pieces each strategy changed.">
        <div className="text-sm font-mono text-white" title={COMPRESSION_USD_NOTE}>
          {fmtTokens(sav.tokens)} {CC_CONTENT} removed · {fmtApproxUsd(sav.usd)}
          {sav.added ? <span className="text-gray-500"> · +{fmtTokens(sav.added)} grew</span> : null}
          <span className="text-[11px] text-gray-500"> · {dist.saved_pct}% of this run's distinct content</span>
        </div>
        <Table head={['Strategy', 'Removed', 'Share', 'Pieces changed', 'Protected', 'Skipped', 'Passed']}>
          {strategyRows(d.strategies, d.strategy_labels).map((s) => (
            <tr key={s.component} className="border-b border-white/5">
              <td className={td}>{s.label}{s.truncated ? <span className="text-gray-500" title="Some requests listed only part of the changed pieces: a lower bound"> *</span> : null}</td>
              <td className={tdr}>{fmtTokens(s.saved)}</td><td className={tdr}>{s.pct}%</td><td className={tdr}>{num(s.changed).toLocaleString()}</td>
              <td className={tdr}>{num(s.protected).toLocaleString()}</td><td className={tdr}>{num(s.skipped).toLocaleString()}</td><td className={tdr}>{num(s.passed).toLocaleString()}</td>
            </tr>
          ))}
        </Table>
        <div className="text-[10px] font-mono text-gray-600">How checks count <InfoTip label="How checks are counted">Protected, skipped and passed count piece checks per request (a re-sent piece is checked again on each request).</InfoTip></div>
      </Section>

      <Section id="D" title="Duplicates and stale content" unit={CC_CONTENT}
        note="A duplicate is a piece with the same source, name and size carried more than once (pieces under 100 are ignored).">
        <div className="text-[11px] font-mono text-gray-300">
          {shownN ? `Request #${shownN}` : 'The shown request'}: {num(waste.request_duplicate_count)} duplicated piece(s), {fmtTokens(waste.request_duplicate_extra)} in extra copies · whole run: {num(waste.run_duplicate_count)} piece(s) carried twice or more in some request
        </div>
        {arr(waste.request_duplicates).length ? (
          <Table head={['Duplicated in the shown request', CC_CONTENT, 'Copies', 'Extra']}>
            {arr(waste.request_duplicates).map((p, i) => (
              <tr key={i} className="border-b border-white/5"><td className={td}>{pieceLabel(p)}</td><td className={tdr}>{fmtTokens(p.content)}</td><td className={tdr}>{p.count}</td><td className={tdr}>{fmtTokens(p.extra)}</td></tr>
            ))}
          </Table>
        ) : null}
        <Table head={['Re-sent the most', CC_CONTENT, 'Requests', 'Re-sent in all']}>
          {arr(waste.resent).map((p, i) => (
            <tr key={i} className="border-b border-white/5"><td className={td}>{pieceLabel(p)}</td><td className={tdr}>{fmtTokens(p.content)}</td><td className={tdr}>{num(p.requests).toLocaleString()}</td><td className={tdr}>{fmtTokens(p.extra)}</td></tr>
          ))}
        </Table>
        <Table head={['Old tool results still in the prompt', CC_CONTENT, 'Age']}
          empty={arr(waste.stale).length ? '' : 'No large tool result (≥ 1,000) older than 50 requests in the shown request.'}>
          {arr(waste.stale).map((p, i) => (
            <tr key={i} className="border-b border-white/5"><td className={td}>{pieceLabel(p)}</td><td className={tdr}>{fmtTokens(p.content)}</td><td className={tdr}>{fmtAge(p)}</td></tr>
          ))}
        </Table>
        <div>
          <div className="text-[11px] font-mono text-gray-400 mb-1">Repeated reads (Advisor, from the session transcript)</div>
          {advisor.error ? <div className="text-[11px] font-mono text-red-400">Could not load: {advisor.error}</div>
            : !advisor.data ? <div className="text-[11px] font-mono text-gray-600">Loading…</div>
              : reads.findings.length ? reads.findings.map((f) => (
                <div key={f.key} className="text-[11px] font-mono text-gray-300">{f.title} · {f.occurrences} repeat load(s){f.usd_saved_est != null ? ` · ≈ ${fmtUsd(f.usd_saved_est)}` : ''}</div>
              )) : <div className="text-[11px] font-mono text-gray-600">{reads.gap || 'No file loaded by three or more agents.'}</div>}
        </div>
      </Section>

      <Section id="E" title="Cache effects" unit="LLM tokens">
        <div className="text-[11px] font-mono text-gray-300">
          Hit rate {fmtRate(a.totals && a.totals.hit_rate)} (cache read ÷ total input) · <span title="The main conversation only (its subagents have their own caches); the Runs list counts the whole family">{num(health.misses)} miss(es) in the main conversation</span> · re-cache cost {fmtUsd(health.miss_cost)}
        </div>
        {causeRows(health.causes).length ? (
          <Table head={['Miss cause', 'Misses']}>
            {causeRows(health.causes).map((c) => <tr key={c.cause} className="border-b border-white/5"><td className={td}>{c.cause}</td><td className={tdr}>{c.n}</td></tr>)}
          </Table>
        ) : <div className="text-[11px] font-mono text-gray-600">No cache misses beyond cold starts.</div>}
        {arr(health.recommendations).length ? (
          <ul className="list-disc list-inside text-[11px] text-gray-400 space-y-1">
            {arr(health.recommendations).map((r) => <li key={r.cause}>{r.advice} <span className="text-gray-500">({r.misses} × {r.cause}, {fmtUsd(r.cost)})</span></li>)}
          </ul>
        ) : null}
      </Section>

      <section className="glass-card p-4 space-y-2" aria-labelledby="ctx-recs">
        <h3 id="ctx-recs" className="text-sm font-bold text-white">Recommendations</h3>
        <div className="text-[11px] text-gray-500 font-mono">Based on measurements <InfoTip label="Where this comes from">Only from the measurements above; none means nothing measured crossed a threshold.</InfoTip></div>
        {arr(d.recommendations).length ? arr(d.recommendations).map((r) => {
          const s = severityStyle(r.severity)
          return (
            <div key={r.key} className="text-[11px] font-mono">
              <span style={{ color: s.color }}>{s.label}</span> <span className="text-gray-200">{r.fact}</span>
              <div className="text-gray-400 ml-4">{r.fix}</div>
            </div>
          )
        }) : <div className="text-[11px] font-mono text-gray-600">No recommendation.</div>}
      </section>

      <Section id="F" title="What-if lab" unit="hypothetical" note="Nothing here changes or sends anything.">
        <SimulationLab />
        <div className="text-[11px] font-mono text-gray-400">
          Re-compress a stored piece of the shown request:{' '}
          {!canView ? 'your role cannot read stored text.'
            : storedPieces.length ? null : 'none of its largest pieces has stored text (content storage is off by default; set CC_PROXY_STORE_CONTENT=1 on the proxy).'}
        </div>
        {canView && storedPieces.length ? (
          <Table head={['Stored piece', CC_CONTENT, '']}>
            {storedPieces.map((p, i) => (
              <tr key={i} className="border-b border-white/5"><td className={td}>{pieceLabel(p)}</td><td className={tdr}>{fmtTokens(p.content)}</td>
                <td className={tdr}><WhatIf packetId={p.packet_id} stored={p.stored} canView={canView} /></td></tr>
            ))}
          </Table>
        ) : null}
      </Section>
    </div>
  )
}
