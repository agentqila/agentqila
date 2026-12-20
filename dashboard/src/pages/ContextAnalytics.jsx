import React, { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useStore } from '../store'
import { apiFetch } from '../api'
import { arr, num, fmtTokens, fetchJson, errText } from '../runsShared'
import { CC_CONTENT, CC_CONTENT_NOTE, fmtFill, shareSegments, kindLabel } from '../contextTab'
import { SimulationLab, WhatIf } from '../components/context/SimulationLab'
import ScopeBar from '../components/ds/ScopeBar'
import InfoTip from '../components/ds/InfoTip'
import RunsBehind from '../components/ds/RunsBehind'
import { withScope } from '../ds/scope'
import ClassicPage from '../components/ds/ClassicPage'
import { ANALYTIC_VIEW, pageScope, scopedUrl, isCounted, scopeMiss, scopedWhat } from '../ds/scopeBehind'
import PageFrame from '../components/ds/PageFrame'

/* Classic Context Analytics (/classic/context-analytics): one span's distinct pieces, each counted once (AQ
   content), and the real context fill of its latest LLM call (LLM tokens). The run page's Context tab has the
   full view (per-request fill, compactions, savings, duplicates, cache). */
function ContextAnalyticsBody() {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [spans, setSpans] = useState([])
  const [spanId, setSpanId] = useState('')
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  // Shared scope: a run / runs / session lists only the spans recorded for those runs (spans carry the run id)
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params, '24h'), [params])
  const setScope = (sc) => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const counted = isCounted(scope)
  const key = params.toString()
  const [spansError, setSpansError] = useState('')
  const [spansLoaded, setSpansLoaded] = useState(false)

  useEffect(() => { setSpans([]); setSpanId(''); setData(null); setSpansLoaded(false); setSpansError('') }, [key])

  useEffect(() => {
    let dead = false
    apiFetch(scopedUrl('/api/spans?limit=20', scope)).then((r) => {
      if (!r.ok && counted && !dead) setSpansError(r.status === 404 ? '404 not found' : `HTTP ${r.status}`)
      return r.ok ? r.json() : []
    }).then((d) => {
      if (dead || !Array.isArray(d)) return
      setSpans(d)
      setSpansLoaded(true)
      // keep the picked span while it is still listed; otherwise the newest one of this scope
      setSpanId((cur) => (cur && d.some((x) => x.span_id === cur) ? cur : (d[0] ? d[0].span_id : '')))
    }).catch(() => {})
    return () => { dead = true }
  }, [debounced, key])

  useEffect(() => {
    let dead = false
    // A scope with no span has nothing to show: never fall back to the latest span of everything.
    if (counted && !spanId) { setData(null); setError(null); return () => { dead = true } }
    fetchJson(spanId ? `/api/context-analytics?span_id=${spanId}` : '/api/context-analytics')
      .then((d) => { if (!dead) { setData(d); setError(null) } })
      .catch((e) => { if (!dead) setError(errText(e)) })
    return () => { dead = true }
  }, [spanId, debounced, counted])

  const dist = (data && data.distinct) || {}
  const seg = shareSegments(dist.by_source)
  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white">Context Analytics (classic)</h1>}
      about={<>One span <InfoTip label="About this view">One span. The run page's Context tab shows the full picture.</InfoTip></>}
    >
      <ScopeBar scope={scope} setScope={setScope} view={ANALYTIC_VIEW} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        rangeNote="The span list shows the newest spans."
        note={counted ? `Only the spans recorded for ${scopedWhat(scope.kind)} are offered; each span is one run's own record.` : 'This is an overall view: the newest spans of all runs. Pick a run or Session ID to see only its spans.'} />
      {counted && spansError ? <div className="text-xs text-red-400 font-mono" data-testid="ctx-scope-error">{scopeMiss(scope.kind, spansError, 'spans')}</div> : null}
      {counted && spansLoaded && !spans.length && !spansError ? (
        <div className="glass-card p-3 text-xs text-gray-400 font-mono" data-testid="ctx-no-span">No data available: no context span was recorded for these runs (the run page's Context tab reads the run itself).</div>) : null}
      <div className="glass-card p-3 flex items-center gap-3">
        <label htmlFor="ctx-span" className="text-[10px] text-gray-500 uppercase tracking-wider font-mono">Span</label>
        <select id="ctx-span" value={spanId} onChange={(e) => setSpanId(e.target.value)}
          className="flex-1 bg-black/40 border border-white/10 rounded px-2 py-1 text-xs text-gray-300 font-mono">
          {spans.map((s) => <option key={s.span_id} value={s.span_id}>{s.agent_id || s.name || 'unknown'} · {s.call_count} calls · {s.start_time ? new Date(s.start_time).toLocaleTimeString() : ''}</option>)}
          {!spans.length ? <option value="">No spans yet</option> : null}
        </select>
      </div>
      {error && !(counted && !spanId) ? <div className="text-xs text-red-400 font-mono">{data ? `Refresh failed: ${error}` : `Could not load context analytics: ${error}`}</div> : null}
      {!data && !error && !(counted && (!spanId || spansError)) ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div> : null}
      {data ? (
        <>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div className="glass-card p-4" title={CC_CONTENT_NOTE}>
              <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Distinct {CC_CONTENT}</div>
              <div className="text-xl font-bold text-white font-mono mt-1">{fmtTokens(dist.content)}</div>
              <div className="text-[10px] text-gray-500 font-mono mt-1">{num(dist.pieces).toLocaleString()} pieces, each counted once · −{num(dist.saved_pct)}% after AQ</div>
            </div>
            <div className="glass-card p-4">
              <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Context fill (latest LLM call)</div>
              <div className="text-xl font-bold text-white font-mono mt-1">{fmtFill(data.llm_context)}</div>
              <div className="text-[10px] text-gray-500 font-mono mt-1">LLM tokens: uncached + cache read + cache write</div>
            </div>
            <div className="glass-card p-4">
              <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">If every re-send were counted</div>
              <div className="text-xl font-bold text-gray-400 font-mono mt-1">{fmtTokens(dist.sent_content)}</div>
              <div className="text-[10px] text-gray-500 font-mono mt-1">{num(dist.rows).toLocaleString()} telemetry rows (one per piece per request)</div>
            </div>
          </div>
          {!num(dist.pieces) ? <div className="glass-card p-3 text-xs text-gray-500 font-mono">No context telemetry recorded for this span.</div> : null}
          {data.truncated ? <div className="text-[11px] text-amber-300 font-mono">Very large span: only the largest pieces up to the read limit are counted.</div> : null}
          {seg.length ? (
            <div className="glass-card p-4">
              <h3 className="text-sm font-bold text-white mb-2">By source <span className="text-[10px] font-mono text-gray-500 uppercase">{CC_CONTENT}</span></h3>
              <div className="flex h-6 rounded overflow-hidden gap-[2px]">{seg.map((s) => <div key={s.key} title={`${s.label}: ${fmtTokens(s.content)} (${s.pct}%)`} style={{ flex: s.content, background: s.color }} />)}</div>
              <div className="flex flex-wrap gap-x-4 gap-y-1 mt-2">{seg.slice(0, 12).map((s) => (
                <span key={s.key} className="flex items-center gap-1.5 text-[11px] font-mono text-gray-400"><span className="w-2.5 h-2.5 rounded-sm" style={{ background: s.color }} />{s.label} <span className="text-gray-500">{fmtTokens(s.content)} · {s.pct}%</span></span>
              ))}</div>
            </div>
          ) : null}
          {arr(data.pieces).length ? (
            <div className="glass-card p-4 overflow-auto">
              <h3 className="text-sm font-bold text-white mb-2">Largest pieces <span className="text-[10px] font-mono text-gray-500 uppercase">{CC_CONTENT}</span></h3>
              <table className="w-full text-[11px] font-mono">
                <thead><tr className="border-b border-white/10 text-gray-500"><th className="text-left py-1">Source</th><th className="text-right">Before</th><th className="text-right">After AQ</th><th className="text-right">Rows</th><th /></tr></thead>
                <tbody>{arr(data.pieces).map((p) => (
                  <tr key={p.id} className="border-b border-white/5 text-gray-300">
                    <td className="py-1">{p.source_type === 'llm_call' || !p.source_type ? `history (${p.source_name})` : kindLabel(p.source_type, p.source_type === 'tool' ? p.source_name : '')}</td>
                    <td className="text-right">{fmtTokens(p.content)}</td><td className="text-right">{fmtTokens(p.after)}</td><td className="text-right">{p.sends}</td>
                    <td className="text-right"><WhatIf packetId={p.id} stored={p.stored} canView={data.can_view_content} /></td>
                  </tr>
                ))}</tbody>
              </table>
              <div className="text-[10px] text-gray-600 font-mono mt-1">What-if <InfoTip label="What what-if does">what-if re-compresses the stored text (hypothetical); it is offered only for pieces whose text is stored.</InfoTip></div>
            </div>
          ) : null}
        </>
      ) : null}
      {counted && !spansError ? <RunsBehind scope={scope} metric="telemetry" testid="ctx-runs-behind" title={`Runs behind these spans (${scopedWhat(scope.kind)})`} /> : null}
      <div className="glass-card p-4">
        <div className="text-[10px] text-gray-500 font-mono mb-1" data-testid="ctx-lab-overall">Hypothetical and overall <InfoTip label="Why the lab is not scoped">Hypothetical and overall: the lab compresses text you paste, so it is not tied to any run or Session ID.</InfoTip></div>
        <h3 className="text-sm font-bold text-white mb-2">Simulation Lab <span className="text-[10px] font-mono text-gray-500 uppercase">hypothetical</span></h3>
        <SimulationLab />
      </div>
    </PageFrame>
  )
}

// a classic (legacy) page: its Why and "Open the run page" above the unchanged body (plan 2026-11-08 slice S12)
export default function ContextAnalytics(props) {
  return <ClassicPage><ContextAnalyticsBody {...props} /></ClassicPage>
}
