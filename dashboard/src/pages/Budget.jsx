import { useEffect, useState } from 'react'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import LoadingSkeleton from '../components/LoadingSkeleton'
import useLoad from '../components/ds/useLoad'
import { usePolling } from '../components/ds/usePolling'
import ScopeBar from '../components/ds/ScopeBar'
import { RunsBehind, OverallParts, ScopeWhat, usePageScope } from '../components/ds/ScopePage'
import { scopeParams, sessionScope } from '../ds/scope'
import { shortId } from '../ds/scopeSearch'
import { budgetView, missText, isCounted, PAGE_SCOPE_VIEW } from '../ds/scopePages'
import { fetchJson } from '../runsShared'
import useTableFilter from '../components/ds/TableFilter'
import InfoTip from '../components/ds/InfoTip'
import StoryTip from '../components/ds/StoryTip'
import { limitsStory } from '../ds/tabStories'
import PageFrame from '../components/ds/PageFrame'

const SOURCE_COLORS = {
  tool:     { bar: '#22c55e', bg: 'bg-green-500',   text: 'text-green-400' },
  user:     { bar: '#3b82f6', bg: 'bg-blue-500',    text: 'text-blue-400' },
  system:   { bar: '#a78bfa', bg: 'bg-purple-400',  text: 'text-purple-400' },
  response: { bar: '#22d3ee', bg: 'bg-cyan-400',    text: 'text-cyan-400' },
  assistant:{ bar: '#22d3ee', bg: 'bg-cyan-400',    text: 'text-cyan-400' },
}

function colOf(type) {
  return SOURCE_COLORS[type] || { bar: '#6b7280', bg: 'bg-gray-500', text: 'text-gray-400' }
}

function BudgetGauge({ used, limit, label }) {
  const pct = limit > 0 ? Math.min(100, (used / limit) * 100) : 0
  const color = pct > 90 ? 'bg-red-500' : pct > 70 ? 'bg-yellow-500' : 'bg-green-500'
  return (
    <div>
      <div className="flex justify-between text-xs mb-1">
        <span className="text-gray-400">{label}</span>
        <span className="text-gray-300">{used?.toLocaleString()} / {limit?.toLocaleString()}</span>
      </div>
      <div className="bg-cc-surface-2 rounded h-3 overflow-hidden">
        <div className={`h-full rounded transition-all ${color}`} style={{ width: `${pct}%` }} />
      </div>
      <div className="text-right text-xs text-gray-500 mt-0.5">{pct.toFixed(1)}%</div>
    </div>
  )
}

function SegmentedBar({ segments, total }) {
  // segments: [{source_type, tokens}]
  if (!segments || segments.length === 0) return null
  const tot = total || segments.reduce((s, seg) => s + (seg.tokens || 0), 0)
  return (
    <div className="flex rounded overflow-hidden h-6 w-full">
      {segments.map((seg, i) => {
        const pct = tot > 0 ? (seg.tokens / tot) * 100 : 0
        const col = colOf(seg.source_type || seg.role)
        return (
          <div
            key={i}
            className={`${col.bg} opacity-80 flex items-center justify-center text-[10px] text-white overflow-hidden`}
            style={{ width: `${pct}%`, minWidth: pct > 5 ? undefined : 0 }}
            title={`${seg.source_type || seg.role}: ${seg.tokens?.toLocaleString()}`}
          >
            {pct > 8 ? seg.source_type || seg.role : ''}
          </div>
        )
      })}
    </div>
  )
}

function SpanTimeline({ steps }) {
  if (!steps || steps.length === 0) return (
    <div className="text-center py-8 text-gray-600">No timeline data</div>
  )
  const maxTokens = steps[steps.length - 1]?.cumulative_tokens || 1

  return (
    <div className="space-y-2">
      {steps.map((step, i) => {
        const pct = maxTokens > 0 ? (step.cumulative_tokens / maxTokens) * 100 : 0
        const col = colOf(step.source_type || step.role)
        return (
          <div key={i} className="flex items-center gap-3">
            <div className="w-6 text-xs text-gray-600 text-right">{i + 1}</div>
            <div className={`w-20 text-xs ${col.text} truncate`}>{step.source_type || step.role || 'unknown'}</div>
            <div className="flex-1 bg-cc-surface-2 rounded h-5 overflow-hidden relative">
              <div
                className={`h-full rounded transition-all ${col.bg} opacity-75`}
                style={{ width: `${pct}%` }}
              />
              <span className="absolute inset-0 flex items-center px-2 text-[10px] text-white/80">
                {step.cumulative_tokens?.toLocaleString()} tokens
              </span>
            </div>
            <div className="w-16 text-xs text-gray-500 text-right">
              +{step.step_tokens?.toLocaleString?.() ?? step.step_tokens}
            </div>
          </div>
        )
      })}
    </div>
  )
}

/* Budget Monitor for one run, a few runs or one session: the token slots (agent / source) of the runs' packets over their
   whole life (GET /api/budget-scope), per run, and the timeline of one of the runs' spans. Money budgets and per-agent
   limits belong to a workspace or an agent, not to a run: they stay overall and are named below. */
function ScopedBudget({ scope, setScope }) {
  const qs = scopeParams(scope).toString()
  const [sc] = useLoad(() => fetchJson(`/api/budget-scope?${qs}`), [qs])
  const d = sc.data
  const v = budgetView(d)
  const fs = useTableFilter(v.slots, ['agent', 'source'], { noun: 'slot' })
  const [spanId, setSpanId] = useState('')
  const [span, setSpan] = useState({ loading: false, data: null })
  const chosen = spanId || (v.spans[0] && v.spans[0].span_id) || ''
  useEffect(() => {
    if (!chosen) { setSpan({ loading: false, data: null }); return undefined }
    let live = true
    setSpan({ loading: true, data: null })
    apiFetch(`/api/budget/${chosen}`).then(r => (r.ok ? r.json() : null)).then(x => { if (live) setSpan({ loading: false, data: x }) }).catch(() => { if (live) setSpan({ loading: false, data: null }) })
    return () => { live = false }
  }, [chosen])
  const th = 'text-left font-normal py-1 pr-3'
  const td = 'py-1 pr-3'
  const sessionName = scope.kind === 'session' ? shortId(scope.sessionId) : undefined
  const fam = d ? { runCount: v.runCount, family: Number(d.family_count) || 0 } : { runCount: 0, family: 0 }
  return (
    <div className="space-y-6" data-testid="budget-scoped">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Budget Monitor</h1>} />
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} sessionName={sessionName} />
      {sc.error ? <div className="text-xs text-red-400 font-mono" data-testid="scope-error">{missText(scope.kind, sc.error, 'the budget')}</div> : null}
      {sc.loading && !d && !sc.error ? <LoadingSkeleton rows={3} /> : null}
      {d ? (
        <>
          <ScopeWhat scope={scope} v={fam} sessions={[]} sessionLink={(id) => `?${scopeParams(sessionScope(id))}`} />
          <div className="bg-cc-surface rounded-xl border border-cc-border p-4 space-y-4" data-testid="budget-scoped-tokens">
            <h3 className="text-sm font-semibold text-gray-400">Token budget of these runs</h3>
            <div className="flex justify-between text-xs"><span className="text-gray-400">Tokens sent after compression</span><span className="text-gray-300 font-semibold">{v.totals.compressed.toLocaleString()}</span></div>
            <SegmentedBar segments={v.sources} total={v.totals.compressed} />
            <div className="text-xs text-gray-500">{v.totals.raw.toLocaleString()} before compression · {v.totals.saved.toLocaleString()} saved · from {v.runs.reduce((n, r) => n + r.packets, 0).toLocaleString()} packets recorded with a run id</div>
            {!v.slots.length ? <div className="text-center py-4 text-gray-600">No packets recorded with a run id for this scope.</div> : (
              <div className="space-y-2">
              {fs.bar}
              <table className="w-full text-xs font-mono" data-testid="budget-scoped-slots">
                <thead className="text-gray-500"><tr><th className={th}>Agent</th><th className={th}>Source</th><th className={th}>Before</th><th className={th}>After</th><th className={th}>Saved</th><th className={th}>Packets</th></tr></thead>
                <tbody>{fs.shown.map(s => (
                  <tr key={s.key} className="border-t border-white/5 text-gray-300"><td className={td}>{s.agent}</td><td className={`${td} ${colOf(s.source).text}`}>{s.source}</td><td className={td}>{s.raw.toLocaleString()}</td><td className={td}>{s.compressed.toLocaleString()}</td><td className={td}>{s.saved.toLocaleString()}</td><td className={td}>{s.calls}</td></tr>))}</tbody>
              </table>
              </div>
            )}
          </div>
          <div className="bg-cc-surface rounded-xl border border-cc-border p-4" data-testid="budget-scoped-span">
            <div className="flex items-center gap-4 mb-4">
              <h3 className="text-sm font-semibold text-gray-400">Per-Span Token Timeline</h3>
              <select aria-label="Span" className="bg-cc-surface-2 border border-cc-border text-gray-300 text-xs rounded px-2 py-1" value={chosen} onChange={e => setSpanId(e.target.value)}>
                {!v.spans.length && <option value="">No spans</option>}
                {v.spans.map(s => <option key={s.span_id} value={s.span_id}>{s.span_id.slice(0, 8)} · run {shortId(s.run_id)} · {s.calls} calls</option>)}
              </select>
            </div>
            {span.loading ? <LoadingSkeleton rows={3} /> : span.data ? <SpanTimeline steps={span.data.steps || span.data.timeline || []} /> : (
              <div className="text-center py-6 text-gray-600">{chosen ? 'No timeline readable for this span.' : 'These runs recorded no span.'}</div>)}
          </div>
          <RunsBehind rows={v.runs.map(r => ({ ...r }))} total={v.total} order="the most tokens first" testid="budget-runs-behind" answers="Which runs hold the tokens?"
            columns={[
              { label: 'Packets', cell: r => r.packets },
              { label: 'Before', cell: r => r.raw.toLocaleString() },
              { label: 'After', cell: r => r.compressed.toLocaleString() },
            ]} />
          <OverallParts page="budget" />
        </>
      ) : null}
    </div>
  )
}

/* Overall (as before), or a scope: one run, a few runs or one session. */
export default function Budget() {
  const { scope, setScope } = usePageScope('24h')
  if (isCounted(scope)) return <ScopedBudget scope={scope} setScope={setScope} />
  return (
    <div className="space-y-6">
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} search rangeNote="The overall budget covers the last 24 hours." />
      <OverallBudget />
    </div>
  )
}

function OverallBudget() {
  const { budgetGlobal, setBudgetGlobal, spanBudget, setSpanBudget, spans, setSpans, selectedSpanId, setSelectedSpanId } = useStore(useShallow(s => ({ budgetGlobal: s.budgetGlobal, setBudgetGlobal: s.setBudgetGlobal, spanBudget: s.spanBudget, setSpanBudget: s.setSpanBudget, spans: s.spans, setSpans: s.setSpans, selectedSpanId: s.selectedSpanId, setSelectedSpanId: s.setSelectedSpanId })))
  const [loading, setLoading] = useState(true)
  const [loadingSpan, setLoadingSpan] = useState(false)

  // Paused while the tab is hidden, refreshed when shown, jittered, backing off while the read fails.
  usePolling(() => {
    async function load() {
      const [budgetRes, spansRes] = await Promise.all([
        apiFetch('/api/budget'),
        apiFetch('/api/spans?limit=20'),
      ])
      if (budgetRes.ok) setBudgetGlobal(await budgetRes.json())
      if (spansRes.ok) {
        const sp = await spansRes.json()
        setSpans(sp)
        if (sp.length > 0 && !selectedSpanId) setSelectedSpanId(sp[0].span_id || sp[0].id)
      }
      setLoading(false)
    }
    return load()
  }, 30000, [])

  useEffect(() => {
    if (!selectedSpanId) return
    async function loadSpan() {
      setLoadingSpan(true)
      const res = await apiFetch(`/api/budget/${selectedSpanId}`)
      if (res.ok) setSpanBudget(await res.json())
      else setSpanBudget(null)
      setLoadingSpan(false)
    }
    loadSpan()
  }, [selectedSpanId])

  const global = budgetGlobal || {}
  const globalSegments = global.by_source || []
  const globalTotal = global.total_tokens || 0
  const limits = global.limits || {}
  const fl = useTableFilter(Object.entries(limits), [e => e[0]], { noun: 'agent limit' })

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">Budget Monitor<StoryTip story={limitsStory(global)} testid="limits-story" /></h1>}>

      {/* Global overview */}
      <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
        <h3 className="text-sm font-semibold text-gray-400 mb-4">Global Token Budget</h3>
        {loading ? (
          <LoadingSkeleton rows={3} />
        ) : (
          <div className="space-y-4">
            {/* Segmented total bar */}
            <div>
              <div className="flex justify-between text-xs mb-1">
                <span className="text-gray-400">Tokens sent to models, last 24 hours (after compression) <InfoTip label="What this is">A flow of tokens across every agent and run, not the content of one context window, so it is not shown as a percentage of a window. Each span below is measured against its own model's window.</InfoTip></span>
                <span className="text-gray-300 font-semibold">{globalTotal?.toLocaleString()}</span>
              </div>
              <SegmentedBar segments={globalSegments} total={globalTotal} />
            </div>

            {/* Per-agent limits */}
            {Object.keys(limits).length > 0 && (
              <div className="space-y-3">
                {fl.bar}
                {fl.shown.map(([agent, lim]) => (
                  <BudgetGauge
                    key={agent}
                    label={agent}
                    used={lim.used}
                    limit={lim.limit}
                  />
                ))}
              </div>
            )}

            {/* Source breakdown */}
            {globalSegments.length > 0 && (
              <div>
                <div className="text-xs text-gray-500 mb-2 uppercase tracking-wide">By Source</div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                  {globalSegments.map((seg, i) => {
                    const col = colOf(seg.source_type || seg.role)
                    return (
                      <div key={i} className="bg-cc-surface-2 rounded p-2">
                        <div className={`text-xs font-semibold ${col.text} capitalize`}>
                          {seg.source_type || seg.role}
                        </div>
                        <div className="text-sm text-gray-300 mt-0.5">{seg.tokens?.toLocaleString()}</div>
                        <div className="text-xs text-gray-600">{seg.pct?.toFixed(1) ?? (globalTotal > 0 ? ((seg.tokens / globalTotal) * 100).toFixed(1) : 0)}%</div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}

            {globalSegments.length === 0 && Object.keys(limits).length === 0 && (
              <div className="text-center py-6 text-gray-600">No budget data yet</div>
            )}
          </div>
        )}
      </div>

      {/* Per-span timeline */}
      <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
        <div className="flex items-center gap-4 mb-4">
          <h3 className="text-sm font-semibold text-gray-400">Per-Span Token Timeline</h3>
          <select
            className="bg-cc-surface-2 border border-cc-border text-gray-300 text-xs rounded px-2 py-1 focus:outline-none focus:border-cc-accent"
            value={selectedSpanId || ''}
            onChange={e => setSelectedSpanId(e.target.value)}
          >
            {spans.length === 0 && <option value="">No spans</option>}
            {spans.map(s => {
              const id = s.span_id || s.id
              return <option key={id} value={id}>{id}</option>
            })}
          </select>
          {/* Legend */}
          <div className="flex items-center gap-3 text-xs text-gray-600 ml-auto">
            {Object.entries(SOURCE_COLORS).slice(0, 4).map(([k, v]) => (
              <span key={k} className="flex items-center gap-1">
                <span className={`inline-block w-2 h-2 rounded-full ${v.bg}`} />
                {k}
              </span>
            ))}
          </div>
        </div>

        {loadingSpan ? (
          <LoadingSkeleton rows={4} />
        ) : spanBudget ? (
          <div className="space-y-4">
            {/* Span summary */}
            <div className="flex gap-4 flex-wrap text-xs">
              {[
                { label: 'Total Tokens', value: spanBudget.total_tokens?.toLocaleString() },
                { label: 'Tokens Saved', value: spanBudget.tokens_saved?.toLocaleString(), color: 'text-green-400' },
                { label: 'Compression', value: `${spanBudget.compression_ratio?.toFixed(3) ?? '—'}×` },
                ...(spanBudget.model_limit ? [{ label: `Of ${spanBudget.model} window`, value: `${spanBudget.final_budget_pct ?? '—'}% of ${spanBudget.model_limit.toLocaleString()}` }] : [{ label: 'Window', value: 'unknown model: not shown' }]),
              ].map(item => (
                <div key={item.label} className="bg-cc-surface-2 rounded px-3 py-2">
                  <div className="text-gray-500">{item.label}</div>
                  <div className={`font-semibold mt-0.5 ${item.color || 'text-gray-300'}`}>{item.value ?? '—'}</div>
                </div>
              ))}
            </div>
            <SpanTimeline steps={spanBudget.steps || spanBudget.timeline || []} />
          </div>
        ) : selectedSpanId ? (
          <div className="text-center py-8 text-gray-600">No budget data for this span</div>
        ) : (
          <div className="text-center py-8 text-gray-600">Select a span above</div>
        )}
      </div>
    </PageFrame>
  )
}
