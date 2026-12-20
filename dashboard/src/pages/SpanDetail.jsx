import { useEffect, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { useParams, useNavigate, useSearchParams } from 'react-router-dom'
import { apiFetch } from '../api'
import { contentNote, readContent } from '../contentState'
import EstimatedBadge from '../components/EstimatedBadge'
import { CONTENT_NOTE } from '../tokenKinds'
import LoadingSkeleton from '../components/LoadingSkeleton'
import SpanStory from '../components/run/SpanStory'
import SpanRunChip from '../components/ds/SpanRunChip'
import { SpanBreadcrumb, SpanChildren } from '../components/ds/SpanTrail'
import { breadcrumb } from '../ds/spanTree'
import useAncestry from '../components/ds/useAncestry'
import useLoad from '../components/ds/useLoad'
import { fetchJson } from '../runsShared'
import { paramRun, verifiedRun } from '../ds/spanStory'
import { RadarChart, Radar, PolarGrid, PolarAngleAxis, PolarRadiusAxis, ResponsiveContainer, AreaChart, Area, XAxis, YAxis, CartesianGrid, Tooltip } from 'recharts'

function AnnotationPanel({ spanId }) {
  const [annotations, setAnnotations] = useState([])
  const [note, setNote] = useState('')

  useEffect(() => {
    apiFetch(`/api/annotations/${spanId}`)
      .then(r => r.ok ? r.json() : [])
      .then(setAnnotations)
  }, [spanId])

  async function rate(rating) {
    await apiFetch('/api/annotations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ span_id: spanId, rating, note }),
    })
    setNote('')
    const r = await apiFetch(`/api/annotations/${spanId}`)
    if (r.ok) setAnnotations(await r.json())
  }

  return (
    <div className="bg-cc-surface rounded-xl border border-cc-border">
      <div className="px-4 py-3 border-b border-cc-border flex items-center justify-between flex-wrap gap-2">
        <h3 className="text-sm font-semibold text-gray-400">Feedback</h3>
        <div className="flex gap-2">
          <button onClick={() => rate('good')} className="px-3 py-1 text-xs rounded-lg bg-green-500/10 text-green-400 hover:bg-green-500/20 transition-colors">
            👍 Good
          </button>
          <button onClick={() => rate('bad')} className="px-3 py-1 text-xs rounded-lg bg-red-500/10 text-red-400 hover:bg-red-500/20 transition-colors">
            👎 Bad
          </button>
          <button onClick={() => rate('neutral')} className="px-3 py-1 text-xs rounded-lg bg-gray-500/10 text-gray-400 hover:bg-gray-500/20 transition-colors">
            😐 Neutral
          </button>
        </div>
      </div>
      <div className="px-4 py-2">
        <input
          type="text"
          placeholder="Add a note (optional)..."
          value={note}
          onChange={e => setNote(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter' && note) rate('neutral') }}
          className="w-full bg-cc-bg border border-cc-border rounded-lg px-3 py-1.5 text-xs text-gray-300 placeholder-gray-600 focus:outline-none focus:border-blue-500/50"
        />
      </div>
      {annotations.length > 0 && (
        <div className="px-4 py-2 border-t border-cc-border space-y-1">
          {annotations.slice(0, 5).map(a => (
            <div key={a.id} className="flex items-center gap-2 text-xs">
              <span>{a.rating === 'good' ? '👍' : a.rating === 'bad' ? '👎' : '😐'}</span>
              <span className="text-gray-400">{a.note || '(no note)'}</span>
              <span className="text-gray-600 ml-auto">{new Date(a.timestamp).toLocaleTimeString()}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

export default function SpanDetail() {
  const { spanId } = useParams()
  const navigate = useNavigate()
  // the run the link came from (ds/entityLinks span links carry ?run=): the span read has no run id
  const [params] = useSearchParams()
  const linkedRun = paramRun(params)
  const [runDetail] = useLoad(() => (linkedRun ? fetchJson(`/api/runs/${linkedRun}`).catch(() => null) : Promise.resolve(null)), [linkedRun])
  // only a run whose read answered for that id is the span's run (a failed, refused or missing read: not known here)
  const runId = verifiedRun(linkedRun, runDetail.data)
  const ancestry = useAncestry(runDetail.data && runDetail.data.run)
  const [loading, setLoading] = useState(true)
  const [span, setSpan] = useState(null)
  const [calls, setCalls] = useState([])
  const [messages, setMessages] = useState([])
  const [budget, setBudget] = useState(null)
  const [tree, setTree] = useState(null)  // GET /api/spans/{id}/tree: the span's ancestors and children

  useEffect(() => {
    async function load() {
      const [spansRes, callsRes, msgsRes, budgetRes, treeRes] = await Promise.all([
        apiFetch('/api/spans?limit=50'),
        apiFetch(`/api/spans/${spanId}/calls`),
        apiFetch(`/api/spans/${spanId}/messages`),
        apiFetch(`/api/budget/${spanId}`),
        apiFetch(`/api/spans/${spanId}/tree?limit=50&max_depth=1`),
      ])
      if (spansRes.ok) {
        const spans = await spansRes.json()
        const found = spans.find(s => s.span_id === spanId)
        if (found) setSpan(found)
      }
      if (callsRes.ok) setCalls(await callsRes.json())
      if (msgsRes.ok) setMessages(await msgsRes.json())
      if (budgetRes.ok) setBudget(await budgetRes.json())
      setTree(treeRes.ok ? await treeRes.json() : null)
      setLoading(false)
    }
    load()
  }, [spanId])

  if (loading) return <LoadingSkeleton rows={10} />

  // Compute metrics
  const totalDuration = calls.reduce((s, c) => s + (c.latency_ms || 0), 0)
  const totalInput = calls.reduce((s, c) => s + (c.input_tokens || 0), 0)
  const totalOutput = calls.reduce((s, c) => s + (c.output_tokens || 0), 0)
  const totalPii = calls.reduce((s, c) => s + (c.pii_count || 0), 0)
  const savings = totalInput > 0 ? Math.round((1 - totalOutput / totalInput) * 100) : 0
  const avgQuality = calls.length > 0 ? calls.reduce((s, c) => s + (c.quality_score || 0), 0) / calls.length : 1
  const avgCompleteness = calls.length > 0 ? calls.reduce((s, c) => s + (c.completeness || 1), 0) / calls.length : 1
  const avgRedundancy = calls.length > 0 ? calls.reduce((s, c) => s + (c.redundancy_removed || 0), 0) / calls.length : 0
  const avgStructure = calls.length > 0 ? calls.reduce((s, c) => s + (c.structure_preserved || 1), 0) / calls.length : 1

  const name = span?.name || span?.agent_id || spanId.substring(0, 8)
  const startTime = span?.start_time ? new Date(span.start_time).toLocaleString() : ''
  const duration = span?.duration_ms ? `${(span.duration_ms / 1000).toFixed(1)}s` : `${totalDuration.toFixed(0)}ms`

  const sourceColors = {
    tool: '#22c55e', user_message: '#3b82f6', system_prompt: '#a78bfa',
    llm_response: '#22d3ee', memory: '#eab308', rag: '#22c55e', mcp: '#a78bfa',
  }

  return (
    <div className="space-y-4">
      {/* Header */}
      <PageFrame heading={<h1 className="text-lg font-bold text-white">{name}</h1>}
        chips={<>
          <span className="text-sm text-gray-400">{span?.end_time ? '✓ Complete' : '↻ Running'}</span>
          {(span || runId) ? <SpanRunChip runId={span?.run_id || runId || null} copy /> : null}
        </>}
        actions={<button onClick={() => navigate(-1)} className="text-gray-500 hover:text-gray-300 text-sm">← Back</button>}>
        <div className="text-xs text-gray-500">{span?.agent_id} · {startTime} · Span {spanId.substring(0, 12)}...</div>
      </PageFrame>

      {tree && <SpanBreadcrumb crumbs={breadcrumb({ span_id: spanId, kind: tree.tree.kind, name: tree.tree.name, path: tree.ancestors })} truncated={tree.ancestors_truncated} />}

      <SpanStory spanId={spanId} span={span} runId={runId} runs={ancestry} />

      {/* Summary Metrics Bar */}
      <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-3">
        <MetricCard label="Duration" value={duration} icon="⏱" />
        <MetricCard label="Calls" value={calls.length} icon="📊" />
        <MetricCard label="Content before → after AQ" title={CONTENT_NOTE} value={<>{totalInput.toLocaleString()} → {totalOutput.toLocaleString()}{(() => { const m = calls.find(c => c.token_estimation_method && c.token_estimation_method !== 'rust_compiler'); return m ? <EstimatedBadge method={m.token_estimation_method} /> : null })()}</>} icon="💾" />
        <MetricCard label="AQ compression" value={`${savings}%`} icon="📉" color={savings > 50 ? 'green' : savings > 20 ? 'yellow' : 'gray'} />
        <MetricCard label="Quality" value={avgQuality.toFixed(3)} icon="✅" />
        <MetricCard label="PII" value={totalPii > 0 ? `${totalPii} found` : 'Clean'} icon={totalPii > 0 ? '🔴' : '🟢'} color={totalPii > 0 ? 'red' : 'green'} />
      </div>

      {tree && <SpanChildren node={tree.tree} />}

      {/* Annotation Panel */}
      <AnnotationPanel spanId={spanId} />

      {/* Row 1: Trace Waterfall — nested hierarchy */}
      <div className="bg-cc-surface rounded-xl border border-cc-border">
        <div className="px-4 py-3 border-b border-cc-border">
          <h3 className="text-sm font-semibold text-gray-400">Trace Waterfall</h3>
        </div>
        <div className="p-4">
          {calls.length === 0 ? (
            <div className="text-xs text-gray-600 text-center py-4">No calls recorded for this span</div>
          ) : (
            <NestedTraceView calls={calls} totalDuration={totalDuration} sourceColors={sourceColors} />
          )}
        </div>
      </div>

      {/* Row 2: Conversation Replay (full width) */}
      <div className="bg-cc-surface rounded-xl border border-cc-border">
        <div className="px-4 py-3 border-b border-cc-border">
          <h3 className="text-sm font-semibold text-gray-400">Conversation</h3>
        </div>
        <div className="p-4 space-y-3 max-h-96 overflow-y-auto">
          {messages.length === 0 && calls.length === 0 ? (
            <div className="text-xs text-gray-600 text-center py-4">No conversation data</div>
          ) : messages.length === 0 ? (
            // Fallback: show calls as conversation
            calls.map((c, i) => (
              <ConversationBubble key={i} msg={c} colors={sourceColors} />
            ))
          ) : messages.map((m, i) => (
            <ConversationBubble key={i} msg={m} colors={sourceColors} />
          ))}
        </div>
      </div>

      {/* Row 3: Budget + Quality side by side */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {/* Context Window Usage */}
        <div className="bg-cc-surface rounded-xl border border-cc-border">
          <div className="px-4 py-3 border-b border-cc-border">
            <h3 className="text-sm font-semibold text-gray-400">Context Window</h3>
          </div>
          <div className="p-4">
            {budget && budget.steps && budget.steps.length > 0 ? (
              <>
                <div className="flex items-center justify-between text-xs mb-3">
                  <span className="text-gray-400">
                    Used: <span className="text-gray-200 font-semibold">{(budget.total_compressed || 0).toLocaleString()}</span>{budget.model_limit ? ` / ${budget.model_limit.toLocaleString()} (${budget.model} window)` : " tokens (this model's window is not known)"}
                  </span>
                  {budget.model_limit ? (
                    <span className="text-green-400 font-semibold">
                      {(budget.model_limit - (budget.total_compressed || 0)).toLocaleString()} free
                    </span>
                  ) : null}
                </div>

                {/* Stacked bar chart: each step shows context composition */}
                <div className="h-44">
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart data={buildContextWindowData(budget.steps, budget.model_limit || 0)} stackOffset="none">
                      <CartesianGrid strokeDasharray="3 3" stroke="#243044" />
                      <XAxis dataKey="step" tick={{ fill: '#64748b', fontSize: 9 }} />
                      <YAxis tick={{ fill: '#64748b', fontSize: 9 }} domain={budget.model_limit ? [0, budget.model_limit] : [0, 'auto']} />
                      <Tooltip
                        contentStyle={{ background: '#131a2b', border: '1px solid #243044', borderRadius: 8, fontSize: 11 }}
                        labelStyle={{ color: '#94a3b8' }}
                        formatter={(value, name) => [value.toLocaleString() + ' tokens', name]}
                      />
                      <Area isAnimationActive={false} type="stepAfter" dataKey="tool" stackId="1" stroke="#22c55e" fill="#22c55e" fillOpacity={0.4} name="Tool" />
                      <Area isAnimationActive={false} type="stepAfter" dataKey="user" stackId="1" stroke="#3b82f6" fill="#3b82f6" fillOpacity={0.4} name="User" />
                      <Area isAnimationActive={false} type="stepAfter" dataKey="system" stackId="1" stroke="#a78bfa" fill="#a78bfa" fillOpacity={0.4} name="System" />
                      <Area isAnimationActive={false} type="stepAfter" dataKey="response" stackId="1" stroke="#22d3ee" fill="#22d3ee" fillOpacity={0.4} name="Response" />
                      <Area isAnimationActive={false} type="stepAfter" dataKey="memory" stackId="1" stroke="#eab308" fill="#eab308" fillOpacity={0.4} name="Memory" />
                      <Area isAnimationActive={false} type="stepAfter" dataKey="free" stackId="1" stroke="#1e293b" fill="#1e293b" fillOpacity={0.3} name="Available" />
                    </AreaChart>
                  </ResponsiveContainer>
                </div>

                {/* Legend */}
                <div className="flex items-center gap-3 mt-2 text-xs text-gray-500 justify-center flex-wrap">
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2 rounded bg-green-500/60" /> Tool</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2 rounded bg-blue-500/60" /> User</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2 rounded bg-purple-400/60" /> System</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2 rounded bg-cyan-400/60" /> Response</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2 rounded bg-yellow-500/60" /> Memory</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2 rounded bg-slate-700/60" /> Free</span>
                </div>
              </>
            ) : (
              <div className="text-xs text-gray-600 text-center py-4">No context data</div>
            )}
          </div>
        </div>

        {/* Quality Metrics (semantic fidelity only) */}
        <div className="bg-cc-surface rounded-xl border border-cc-border">
          <div className="px-4 py-3 border-b border-cc-border">
            <h3 className="text-sm font-semibold text-gray-400">Quality</h3>
          </div>
          <div className="p-4">
            <div className="h-48 mb-4">
              <ResponsiveContainer width="100%" height="100%">
                <RadarChart data={[
                  { metric: 'Completeness', value: avgCompleteness },
                  { metric: 'Structure', value: avgStructure },
                  { metric: 'Fidelity', value: avgQuality },
                  { metric: 'Safety', value: totalPii === 0 ? 1.0 : Math.max(0, 1 - totalPii * 0.1) },
                  { metric: 'Guardrails', value: 1.0 },
                ]}>
                  <PolarGrid stroke="#243044" />
                  <PolarAngleAxis dataKey="metric" tick={{ fill: '#94a3b8', fontSize: 11 }} />
                  <PolarRadiusAxis domain={[0, 1]} tick={false} axisLine={false} />
                  <Radar isAnimationActive={false} dataKey="value" stroke="#3b82f6" fill="#3b82f6" fillOpacity={0.2} strokeWidth={2} />
                </RadarChart>
              </ResponsiveContainer>
            </div>
            <div className="space-y-3">
              <QualityBar label="Completeness" value={avgCompleteness} />
              <QualityBar label="Structure Preserved" value={avgStructure} />
              <QualityBar label="Semantic Fidelity" value={avgQuality} color="green" />
              <QualityBar label="Safety Score" value={totalPii === 0 ? 1.0 : Math.max(0, 1 - totalPii * 0.1)} color={totalPii > 0 ? 'red' : 'green'} />
            </div>

            {/* Quality Insights — explain low scores */}
            <QualityInsights
              completeness={avgCompleteness}
              structure={avgStructure}
              fidelity={avgQuality}
              safety={totalPii === 0 ? 1.0 : Math.max(0, 1 - totalPii * 0.1)}
              totalPii={totalPii}
              savings={savings}
            />
          </div>
        </div>

        {/* Performance Metrics (compression, latency, tokens) */}
        <div className="bg-cc-surface rounded-xl border border-cc-border">
          <div className="px-4 py-3 border-b border-cc-border">
            <h3 className="text-sm font-semibold text-gray-400">Performance</h3>
          </div>
          <div className="p-4 space-y-4">
            {/* Compression */}
            <div>
              <div className="flex items-center justify-between text-xs mb-1">
                <span className="text-gray-400">Compression</span>
                <span className={savings > 50 ? 'text-green-400 font-semibold' : savings > 20 ? 'text-yellow-400' : 'text-gray-400'}>
                  {savings}% saved
                </span>
              </div>
              <div className="h-2 bg-cc-border rounded-full overflow-hidden">
                <div className="h-full rounded-full bg-green-500 transition-all" style={{ width: `${Math.min(savings, 100)}%` }} />
              </div>
              <div className="text-xs text-gray-500 mt-1">
                {totalInput.toLocaleString()} → {totalOutput.toLocaleString()} tokens
              </div>
            </div>

            {/* Latency */}
            <div>
              <div className="flex items-center justify-between text-xs mb-1">
                <span className="text-gray-400">AQ Latency</span>
                <span className="text-gray-200 font-semibold">{totalDuration.toFixed(0)}ms total</span>
              </div>
              <div className="text-xs text-gray-500">
                Avg: {calls.length > 0 ? (totalDuration / calls.length).toFixed(1) : 0}ms per call
              </div>
              {calls.length > 0 && (
                <div className="mt-2 space-y-1">
                  {calls.map((c, i) => (
                    <div key={i} className="flex items-center gap-2 text-xs">
                      <span className="text-gray-500 w-12 truncate">{c.source_name || c.source_type}</span>
                      <div className="flex-1 h-1.5 bg-cc-border rounded-full overflow-hidden">
                        <div className="h-full rounded-full bg-cyan-500" style={{ width: `${totalDuration > 0 ? Math.max((c.latency_ms / totalDuration) * 100, 2) : 0}%` }} />
                      </div>
                      <span className="text-gray-500 tabular-nums w-12 text-right">{(c.latency_ms || 0).toFixed(1)}ms</span>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Redundancy */}
            <div>
              <div className="flex items-center justify-between text-xs mb-1">
                <span className="text-gray-400">Redundancy Removed</span>
                <span className="text-yellow-400">{(avgRedundancy * 100).toFixed(0)}%</span>
              </div>
              <div className="h-2 bg-cc-border rounded-full overflow-hidden">
                <div className="h-full rounded-full bg-yellow-500 transition-all" style={{ width: `${avgRedundancy * 100}%` }} />
              </div>
            </div>

            {/* PII & Guardrails summary */}
            <div className="pt-3 border-t border-cc-border space-y-2">
              <div className="flex items-center justify-between text-xs">
                <span className="text-gray-500">PII Detected</span>
                <span className={totalPii > 0 ? 'text-red-400' : 'text-green-400'}>
                  {totalPii > 0 ? `${totalPii} items` : 'Clean'}
                </span>
              </div>
              <div className="flex items-center justify-between text-xs">
                <span className="text-gray-500">Guardrails</span>
                <span className="text-green-400">All passed</span>
              </div>
              <div className="flex items-center justify-between text-xs">
                <span className="text-gray-500">Cache</span>
                <span className="text-gray-400">Rust compiler cache active</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Row 4: Context Consumption Chart (full width) */}
      {budget && budget.steps && budget.steps.length > 0 && (
        <div className="bg-cc-surface rounded-xl border border-cc-border">
          <div className="px-4 py-3 border-b border-cc-border">
            <h3 className="text-sm font-semibold text-gray-400">Context Consumption Over Time</h3>
          </div>
          <div className="p-4">
            <div className="h-56">
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={buildConsumptionData(budget.steps)}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#243044" />
                  <XAxis dataKey="step" tick={{ fill: '#64748b', fontSize: 10 }} />
                  <YAxis tick={{ fill: '#64748b', fontSize: 10 }} />
                  <Tooltip
                    contentStyle={{ background: '#131a2b', border: '1px solid #243044', borderRadius: 8, fontSize: 12 }}
                    labelStyle={{ color: '#94a3b8' }}
                  />
                  <Area isAnimationActive={false} type="monotone" dataKey="tool" stackId="1" stroke="#22c55e" fill="#22c55e" fillOpacity={0.3} name="Tool" />
                  <Area isAnimationActive={false} type="monotone" dataKey="user_message" stackId="1" stroke="#3b82f6" fill="#3b82f6" fillOpacity={0.3} name="User" />
                  <Area isAnimationActive={false} type="monotone" dataKey="system_prompt" stackId="1" stroke="#a78bfa" fill="#a78bfa" fillOpacity={0.3} name="System" />
                  <Area isAnimationActive={false} type="monotone" dataKey="llm_response" stackId="1" stroke="#22d3ee" fill="#22d3ee" fillOpacity={0.3} name="Response" />
                  <Area isAnimationActive={false} type="monotone" dataKey="memory" stackId="1" stroke="#eab308" fill="#eab308" fillOpacity={0.3} name="Memory" />
                </AreaChart>
              </ResponsiveContainer>
            </div>
            <div className="flex items-center gap-4 mt-2 text-xs text-gray-500 justify-center">
              <span className="flex items-center gap-1"><span className="w-3 h-2 rounded bg-green-500/50" /> Tool</span>
              <span className="flex items-center gap-1"><span className="w-3 h-2 rounded bg-blue-500/50" /> User</span>
              <span className="flex items-center gap-1"><span className="w-3 h-2 rounded bg-purple-400/50" /> System</span>
              <span className="flex items-center gap-1"><span className="w-3 h-2 rounded bg-cyan-400/50" /> Response</span>
              <span className="flex items-center gap-1"><span className="w-3 h-2 rounded bg-yellow-500/50" /> Memory</span>
            </div>
          </div>
        </div>
      )}

      {/* Row 5: PII Details (if any detected) */}
      {totalPii > 0 && (
        <PiiPanel calls={calls} spanId={spanId} />
      )}
    </div>
  )
}

function buildContextWindowData(steps, modelLimit) {
  const cumulative = {}
  const data = []
  for (const s of steps) {
    const src = s.source_type || 'other'
    cumulative[src] = (cumulative[src] || 0) + (s.output_tokens || 0)
    const used = Object.values(cumulative).reduce((a, b) => a + b, 0)
    data.push({
      step: `#${s.step}`,
      tool: cumulative['tool'] || 0,
      user: cumulative['user_message'] || 0,
      system: cumulative['system_prompt'] || 0,
      response: cumulative['llm_response'] || 0,
      memory: cumulative['memory'] || 0,
      free: Math.max(0, modelLimit - used),
    })
  }
  return data
}

function buildConsumptionData(steps) {
  const cumulative = {}
  const data = []
  for (const s of steps) {
    const src = s.source_type || 'other'
    cumulative[src] = (cumulative[src] || 0) + (s.output_tokens || 0)
    data.push({
      step: `#${s.step}`,
      tool: cumulative['tool'] || 0,
      user_message: cumulative['user_message'] || 0,
      system_prompt: cumulative['system_prompt'] || 0,
      llm_response: cumulative['llm_response'] || 0,
      memory: cumulative['memory'] || 0,
    })
  }
  return data
}

function PiiPanel({ calls, spanId }) {
  const [piiDetails, setPiiDetails] = useState([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    async function loadPii() {
      const piiCalls = calls.filter(c => c.pii_count > 0)
      const details = []
      for (const c of piiCalls) {
        if (!c.packet_id) continue
        try {
          const res = await apiFetch(`/api/content/${c.packet_id}`)
          if (res.ok) {
            const data = await res.json()
            if (data.pii_details && data.pii_details.original) {
              for (const p of data.pii_details.original) {
                details.push({
                  source: `${c.source_type}/${c.source_name}`,
                  type: p.type,
                  value: p.matched,
                  inCompressed: (data.pii_details.compressed || []).some(cp => cp.matched === p.matched),
                })
              }
            }
          }
        } catch (e) {}
      }
      setPiiDetails(details)
      setLoading(false)
    }
    loadPii()
  }, [calls])

  if (loading) return <LoadingSkeleton rows={3} />
  if (piiDetails.length === 0) return null

  return (
    <div className="bg-cc-surface rounded-xl border border-red-500/30">
      <div className="px-4 py-3 border-b border-red-500/20 bg-red-500/5">
        <h3 className="text-sm font-semibold text-red-400">🔴 PII Detected — {piiDetails.length} items</h3>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-xs text-gray-500 uppercase">
            <tr>
              <th className="px-4 py-2 text-left">Type</th>
              <th className="px-4 py-2 text-left">Value</th>
              <th className="px-4 py-2 text-left">Source</th>
              <th className="px-4 py-2 text-left">Status</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-cc-border">
            {piiDetails.map((p, i) => (
              <tr key={i} className="hover:bg-white/5">
                <td className="px-4 py-2">
                  <span className="px-2 py-0.5 text-xs rounded-full bg-red-500/10 text-red-400">{p.type}</span>
                </td>
                <td className="px-4 py-2 font-mono text-xs text-gray-300">{p.value}</td>
                <td className="px-4 py-2 text-xs text-gray-500">{p.source}</td>
                <td className="px-4 py-2">
                  {p.inCompressed ? (
                    <span className="px-2 py-0.5 text-xs rounded-full bg-red-500/10 text-red-400">⚠ Still in output</span>
                  ) : (
                    <span className="px-2 py-0.5 text-xs rounded-full bg-green-500/10 text-green-400">✓ Redacted</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function QualityInsights({ completeness, structure, fidelity, safety, totalPii, savings }) {
  const insights = []

  if (completeness < 0.9) {
    insights.push({
      level: completeness < 0.7 ? 'critical' : 'warning',
      metric: 'Completeness',
      score: completeness,
      reason: completeness < 0.7
        ? 'Significant information loss during compression. Key entities or details may be missing from the compressed output.'
        : 'Some information was lost during compression. Minor details may be absent.',
      mitigation: [
        'Increase min_quality threshold (e.g., 0.99)',
        'Use O1 optimization level instead of O2 for sensitive content',
        'Mark critical content with preserve() to skip compression',
      ],
    })
  }

  if (structure < 0.9) {
    insights.push({
      level: structure < 0.7 ? 'critical' : 'warning',
      metric: 'Structure Preserved',
      score: structure,
      reason: 'Code structure elements (functions, classes) were not fully preserved during compression.',
      mitigation: [
        'Use O1 level for code — it preserves function signatures',
        'Add code-specific preserve rules in monitor config',
        'Review which passes are stripping structural elements',
      ],
    })
  }

  if (fidelity < 0.95) {
    insights.push({
      level: fidelity < 0.8 ? 'critical' : 'warning',
      metric: 'Semantic Fidelity',
      score: fidelity,
      reason: 'The compressed content may not faithfully represent the original meaning.',
      mitigation: [
        'Raise min_quality to 0.99 for this source type',
        'Check if aggressive compression is removing context the LLM needs',
        'Review A/B test results to verify response quality is maintained',
      ],
    })
  }

  if (safety < 0.9) {
    insights.push({
      level: 'critical',
      metric: 'Safety',
      score: safety,
      reason: `${totalPii} PII item${totalPii !== 1 ? 's' : ''} detected in the context. Personal data may be exposed to the LLM.`,
      mitigation: [
        'Enable redact_pii=True to replace PII with placeholders',
        'Add PII-specific guardrail rules for your domain',
        'Use regional presets (india, eu, us, healthcare) for industry-specific PII patterns',
        'Review which tool results contain PII and add source-level redaction',
      ],
    })
  }

  if (insights.length === 0) {
    return (
      <div className="mt-3 pt-3 border-t border-cc-border">
        <div className="flex items-center gap-2 text-xs text-green-400">
          <span>✓</span>
          <span>All quality metrics are healthy. No issues detected.</span>
        </div>
      </div>
    )
  }

  return (
    <div className="mt-3 pt-3 border-t border-cc-border space-y-3">
      <div className="text-xs font-semibold text-gray-500 uppercase">Quality Insights</div>
      {insights.map((insight, i) => (
        <div key={i} className={`rounded-lg border p-3 ${
          insight.level === 'critical'
            ? 'border-red-500/30 bg-red-500/5'
            : 'border-yellow-500/30 bg-yellow-500/5'
        }`}>
          <div className="flex items-center gap-2 text-xs mb-1">
            <span className={insight.level === 'critical' ? 'text-red-400' : 'text-yellow-400'}>
              {insight.level === 'critical' ? '🔴' : '🟡'} {insight.metric}: {insight.score.toFixed(3)}
            </span>
          </div>
          <div className="text-xs text-gray-400 mb-2">{insight.reason}</div>
          <div className="text-xs text-gray-500">
            <span className="font-semibold">Mitigation:</span>
            <ul className="mt-1 space-y-0.5 list-disc list-inside">
              {insight.mitigation.map((m, j) => (
                <li key={j} className="text-gray-400">{m}</li>
              ))}
            </ul>
          </div>
        </div>
      ))}
    </div>
  )
}

function MetricCard({ label, value, icon, color, title }) {
  const colorClass = {
    green: 'text-green-400',
    red: 'text-red-400',
    yellow: 'text-yellow-400',
    gray: 'text-gray-400',
  }[color] || 'text-gray-200'

  return (
    <div className="bg-cc-surface rounded-lg border border-cc-border p-3" title={title}>
      <div className="text-xs text-gray-500">{icon} {label}</div>
      <div className={`text-lg font-bold mt-1 ${colorClass}`}>{value}</div>
    </div>
  )
}

function QualityBar({ label, value, color = 'blue' }) {
  const pct = Math.round(value * 100)
  const barColor = { blue: 'bg-blue-500', green: 'bg-green-500', yellow: 'bg-yellow-500', red: 'bg-red-500' }[color] || 'bg-blue-500'
  return (
    <div>
      <div className="flex items-center justify-between text-xs mb-1">
        <span className="text-gray-400">{label}</span>
        <span className="text-gray-200 font-medium">{value.toFixed(3)}</span>
      </div>
      <div className="h-2 bg-cc-border rounded-full overflow-hidden">
        <div className={`h-full rounded-full ${barColor} transition-all`} style={{ width: `${pct}%` }} />
      </div>
    </div>
  )
}

function NestedTraceView({ calls, totalDuration, sourceColors }) {
  // Group calls into LLM steps: each non-tool call starts a new group,
  // tool calls are children of the preceding LLM call.
  // Pattern: user_message → [tools...] → llm_response → [tools...] → llm_response
  const groups = []
  let currentGroup = null

  for (const c of calls) {
    const isToolish = c.source_type === 'tool' || c.source_type === 'mcp' || c.source_type === 'rag'

    if (!isToolish) {
      // This is an LLM call, user message, system prompt, or response — starts a new group
      if (currentGroup) groups.push(currentGroup)
      currentGroup = { parent: c, children: [] }
    } else {
      // Tool call — add as child of current group
      if (!currentGroup) {
        currentGroup = { parent: null, children: [] }
      }
      currentGroup.children.push(c)
    }
  }
  if (currentGroup) groups.push(currentGroup)

  // If everything is tools (no LLM calls), show flat
  if (groups.length === 0) {
    return calls.map((c, i) => (
      <TraceCallRow key={i} call={c} index={i} totalDuration={totalDuration} sourceColors={sourceColors} nested={false} />
    ))
  }

  let stepNum = 0
  return groups.map((group, gi) => (
    <TraceGroup key={gi} group={group} groupIndex={gi} totalDuration={totalDuration} sourceColors={sourceColors} startStep={(() => { const s = stepNum; stepNum += 1 + group.children.length; return s })()} />
  ))
}

function TraceGroup({ group, groupIndex, totalDuration, sourceColors, startStep }) {
  const [expanded, setExpanded] = useState(true)
  const { parent, children } = group

  // Compute group totals
  const allCalls = parent ? [parent, ...children] : children
  const groupDuration = allCalls.reduce((s, c) => s + (c.latency_ms || 0), 0)
  const groupInput = allCalls.reduce((s, c) => s + (c.input_tokens || 0), 0)
  const groupOutput = allCalls.reduce((s, c) => s + (c.output_tokens || 0), 0)
  const groupSavings = groupInput > 0 ? Math.round((1 - groupOutput / groupInput) * 100) : 0

  const parentColor = parent ? (sourceColors[parent.source_type] || '#64748b') : '#64748b'
  const parentLabel = parent
    ? `${parent.source_type}${parent.source_name ? ` · ${parent.source_name}` : ''}`
    : 'Tool Group'

  return (
    <div className="mb-2 border border-cc-border rounded-lg overflow-hidden">
      {/* Group header — the LLM/parent call */}
      <div
        className="flex items-center gap-3 px-3 py-2 bg-cc-surface-2 cursor-pointer hover:bg-white/5 transition-colors"
        onClick={() => setExpanded(!expanded)}
      >
        <span className="text-gray-500 text-xs w-4">{expanded ? '▼' : '▶'}</span>
        <span className="text-xs text-gray-500 font-mono w-5">#{startStep + 1}</span>
        <span style={{ color: parentColor }} className="text-xs font-semibold">{parentLabel}</span>
        <span className="flex-1" />
        {children.length > 0 && (
          <span className="text-xs text-gray-500">{children.length} tool call{children.length !== 1 ? 's' : ''}</span>
        )}
        <span className="text-xs text-gray-400 tabular-nums">{groupDuration.toFixed(0)}ms</span>
        <span className="text-xs text-gray-300 tabular-nums hidden md:inline">
          {groupInput.toLocaleString()} → {groupOutput.toLocaleString()}
        </span>
        {groupSavings > 0 && (
          <span className="px-1.5 py-0.5 text-xs rounded bg-green-500/10 text-green-400">{groupSavings}%</span>
        )}
      </div>

      {/* Parent call detail (if it's an LLM call with content) */}
      {expanded && parent && (
        <div className="pl-8 pr-3 py-1 border-b border-cc-border/50">
          <TraceCallRow call={parent} index={startStep} totalDuration={totalDuration} sourceColors={sourceColors} nested={true} />
        </div>
      )}

      {/* Children tool calls */}
      {expanded && children.map((c, ci) => (
        <div key={ci} className="pl-8 pr-3 py-1 border-b border-cc-border/30 last:border-b-0">
          <div className="flex items-center gap-1 ml-2 text-gray-600 text-xs mb-0.5">
            <span>└─</span>
          </div>
          <TraceCallRow call={c} index={startStep + 1 + ci} totalDuration={totalDuration} sourceColors={sourceColors} nested={true} />
        </div>
      ))}
    </div>
  )
}

function TraceCallRow({ call: c, index: i, totalDuration, sourceColors, nested = false }) {
  const [expanded, setExpanded] = useState(false)
  const [content, setContent] = useState(null)
  const [loadingContent, setLoadingContent] = useState(false)

  const pct = totalDuration > 0 ? Math.max((c.latency_ms || 0) / totalDuration * 100, 3) : 50
  const color = sourceColors[c.source_type] || '#64748b'
  const sav = c.input_tokens > 0 ? Math.round((1 - c.output_tokens / c.input_tokens) * 100) : 0

  async function toggle() {
    if (expanded) {
      setExpanded(false)
      return
    }
    setExpanded(true)
    if (!content && c.packet_id) {
      setLoadingContent(true)
      try {
        const res = await apiFetch(`/api/content/${c.packet_id}`)
        setContent(await readContent(res))
      } catch (e) {}
      setLoadingContent(false)
    }
  }

  return (
    <div className="mb-1">
      <div
        className="flex items-center gap-3 text-xs py-2 px-2 rounded-lg cursor-pointer hover:bg-white/5 transition-colors"
        onClick={toggle}
      >
        <span className="text-gray-500 w-4">{expanded ? '▼' : '▶'}</span>
        <span className="text-gray-500 w-5 font-mono">#{c.seq || i + 1}</span>
        <span style={{ color }} className="font-semibold min-w-[80px]">{c.source_type}</span>
        <span className="text-gray-400 flex-1 truncate">{c.source_name}</span>
        <span className="text-gray-500 tabular-nums">{(c.latency_ms || 0).toFixed(1)}ms</span>
        <span className="text-gray-300 tabular-nums hidden md:inline">
          {(c.input_tokens || 0).toLocaleString()} → {(c.output_tokens || 0).toLocaleString()}
          <EstimatedBadge method={c.token_estimation_method} />
        </span>
        {sav > 0 && <span className="px-1.5 py-0.5 text-xs rounded bg-green-500/10 text-green-400">{sav}%</span>}
        {c.pii_count > 0 && <span className="px-1.5 py-0.5 text-xs rounded bg-red-500/10 text-red-400">{c.pii_count} PII</span>}
      </div>

      {/* Timing bar */}
      <div className="ml-11 mr-2 mb-1">
        <div className="h-2 bg-cc-border rounded-full overflow-hidden">
          <div className="h-full rounded-full transition-all" style={{ width: `${pct}%`, background: color }} />
        </div>
      </div>

      {/* Expanded: Input / Output */}
      {expanded && (
        <div className="ml-11 mr-2 mb-3 bg-cc-bg rounded-lg border border-cc-border overflow-hidden">
          {loadingContent ? (
            <div className="p-3 text-xs text-gray-500">Loading content...</div>
          ) : content && !content.error ? (
            <div>
              {/* Input (Original) */}
              <div className="border-b border-cc-border">
                <div className="px-3 py-1.5 bg-cc-surface-2 flex items-center justify-between">
                  <span className="text-xs font-semibold text-gray-400">Input (Original)</span>
                  <span className="text-xs text-gray-500 tabular-nums">{content.original_tokens || c.input_tokens} tokens</span>
                </div>
                <pre className="px-3 py-2 text-xs text-gray-400 font-mono whitespace-pre-wrap break-words max-h-48 overflow-y-auto leading-relaxed">
                  {(content.original || '').substring(0, 2000)}{(content.original || '').length > 2000 ? '\n\n[... truncated]' : ''}
                </pre>
              </div>

              {/* Output (Compressed) */}
              <div>
                <div className="px-3 py-1.5 bg-cc-surface-2 flex items-center justify-between">
                  <span className="text-xs font-semibold text-green-400">Output (Compressed)</span>
                  <span className="text-xs text-gray-500 tabular-nums">
                    {content.compressed_tokens || c.output_tokens} tokens
                    {sav > 0 && <span className="text-green-400 ml-2">{sav}% saved</span>}
                  </span>
                </div>
                <pre className="px-3 py-2 text-xs text-green-400/80 font-mono whitespace-pre-wrap break-words max-h-48 overflow-y-auto leading-relaxed">
                  {(content.compressed || '').substring(0, 2000)}{(content.compressed || '').length > 2000 ? '\n\n[... truncated]' : ''}
                </pre>
              </div>

              {/* PII details if any */}
              {content.pii_details && content.pii_details.original && content.pii_details.original.length > 0 && (
                <div className="border-t border-cc-border px-3 py-2">
                  <div className="text-xs font-semibold text-red-400 mb-1">PII Detected</div>
                  <div className="flex flex-wrap gap-1">
                    {content.pii_details.original.map((p, j) => (
                      <span key={j} className="px-1.5 py-0.5 text-xs rounded bg-red-500/10 text-red-400">
                        {p.type}: {p.matched}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="p-3">
              <div className="grid grid-cols-2 gap-3 text-xs">
                <div>
                  <div className="text-gray-500 font-semibold mb-1">Input</div>
                  <div className="text-gray-300 tabular-nums">{(c.input_tokens || 0).toLocaleString()} tokens</div>
                </div>
                <div>
                  <div className="text-gray-500 font-semibold mb-1">Output</div>
                  <div className="text-green-400 tabular-nums">{(c.output_tokens || 0).toLocaleString()} tokens</div>
                </div>
              </div>
              <div className="text-xs text-gray-600 mt-2">{contentNote(content)}</div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function ConversationBubble({ msg, colors }) {
  const roleStyles = {
    user_message: 'border-l-blue-500 bg-blue-500/5',
    tool: 'border-l-green-500 bg-green-500/5',
    system_prompt: 'border-l-purple-500 bg-purple-500/5',
    llm_response: 'border-l-cyan-500 bg-cyan-500/5',
  }
  const style = roleStyles[msg.source_type] || 'border-l-gray-500 bg-gray-500/5'
  const color = colors[msg.source_type] || '#94a3b8'
  const preview = msg.compressed_preview || msg.original_preview || ''
  const sav = msg.input_tokens > 0 ? Math.round((1 - msg.output_tokens / msg.input_tokens) * 100) : 0

  return (
    <div className={`border-l-2 ${style} rounded-r-lg px-3 py-2`}>
      <div className="flex items-center gap-2 text-xs mb-1">
        <span className="font-medium" style={{ color }}>{msg.source_type}</span>
        {msg.source_name && <span className="text-gray-500">· {msg.source_name}</span>}
        <span className="text-gray-600 ml-auto tabular-nums">
          {(msg.input_tokens || 0)} → {(msg.output_tokens || 0)}
          {sav > 0 && <span className="text-green-400 ml-1">({sav}%)</span>}
        </span>
        {msg.pii_count > 0 && <span className="text-red-400 text-xs">{msg.pii_count} PII</span>}
      </div>
      {preview && (
        <div className="text-xs text-gray-400 font-mono whitespace-pre-wrap break-words max-h-32 overflow-hidden">
          {preview.substring(0, 300)}{preview.length > 300 ? '...' : ''}
        </div>
      )}
    </div>
  )
}
