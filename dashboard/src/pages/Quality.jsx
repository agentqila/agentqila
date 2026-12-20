import { useEffect, useMemo, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useSearchParams } from 'react-router-dom'
import {
  RadarChart, Radar, PolarGrid, PolarAngleAxis, ResponsiveContainer,
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend,
} from 'recharts'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import LoadingSkeleton from '../components/LoadingSkeleton'
import ScopeBar from '../components/ds/ScopeBar'
import RunsBehind from '../components/ds/RunsBehind'
import InfoTip from '../components/ds/InfoTip'
import { HEURISTIC_NOTE, HALLUCINATION_NOTE } from '../ds/evalHonesty'
import { withScope } from '../ds/scope'
import { pollWhileVisible } from '../ds/polling'
import { ANALYTIC_VIEW, pageScope, scopedUrl, isCounted, scopeMiss, scopedWhat } from '../ds/scopeBehind'
import StoryTip from '../components/ds/StoryTip'
import { checksStory } from '../ds/tabStories'

const RADAR_METRICS = [
  { key: 'completeness',        label: 'Completeness' },
  { key: 'redundancy_removed',  label: 'Redundancy\nRemoved' },
  { key: 'structure_preserved', label: 'Structure\nPreserved' },
  { key: 'avg_quality',         label: 'Avg Quality' },
  { key: 'semantic_fidelity',   label: 'Semantic\nFidelity' },
]

function buildRadarData(stats) {
  if (!stats) return []
  return RADAR_METRICS.map(m => ({
    metric: m.label.replace('\n', ' '),
    value: Math.round((stats[m.key] ?? 0) * 100),
  }))
}

// the newest span that recorded calls, so the table opens on data
const firstWithCalls = sp => { const s = sp.find(x => (x.call_count || 0) > 0) || sp[0]; return s.span_id || s.id }

// Where a span came from: the run (a conversation with a client), the turn inside it, and the span's own kind.
const shortWhen = iso => (iso ? new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '')
const runLabel = l => l && l.run_id
  ? [l.client || 'run', l.model, shortWhen(l.run_started), l.run_requests ? `${l.run_requests} requests` : '', l.title].filter(Boolean).join(' · ')
  : 'Spans without a run'
const spanOptionLabel = s => {
  const l = s.lineage || {}
  const what = l.kind === 'agent' ? 'Subagent' : `Turn ${l.turn ?? '?'}`
  return `${what} · ${s.call_count ?? 0} calls · ${shortWhen(s.start_time)} · ${String(s.span_id || s.id).slice(0, 8)}`
}
// Span kinds as people read them: the span kind 'run' is one turn of work, never the bare word 'run'.
const SPAN_KIND = { conversation: 'Conversation', run: 'Turn work', agent: 'Agent', tool: 'Tool call' }
const spanKindLabel = k => SPAN_KIND[k] || k || 'span'
const spanLineage = s => {
  const l = s.lineage || {}
  if (!l.run_id) return 'No run recorded for this span'
  const parent = l.parent_kind ? `${spanKindLabel(l.parent_kind)}${l.parent_turn != null ? ` turn ${l.parent_turn}` : ''}` : ''
  return [`Run: ${runLabel(l)}`, parent ? `inside ${parent}` : '', `${spanKindLabel(l.kind)}${l.turn != null ? ` (turn ${l.turn})` : ''}`].filter(Boolean).join(' › ')
}

export default function Quality() {
  const { stats: storeStats, setStats, spans: storeSpans, setSpans } = useStore(useShallow(s => ({ stats: s.stats, setStats: s.setStats, spans: s.spans, setSpans: s.setSpans })))
  const [spanCalls, setSpanCalls] = useState([])
  const [selectedSpanId, setSelectedSpanId] = useState(null)
  const [loadingCalls, setLoadingCalls] = useState(false)
  const [trendData, setTrendData] = useState([])
  // Shared scope: a run / runs / session reads those runs' whole life into local state (the global store keeps the overall view)
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params, '24h'), [params])
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const counted = isCounted(scope)
  const key = params.toString()
  const [scoped, setScoped] = useState({ stats: null, spans: [], error: '' })
  const stats = counted ? scoped.stats : storeStats
  const spans = counted ? scoped.spans : storeSpans
  const selectedSpan = spans.find(x => (x.span_id || x.id) === selectedSpanId)
  const spanGroups = useMemo(() => {
    const by = new Map()
    for (const x of spans) {
      const k = x.lineage?.run_id || ''
      if (!by.has(k)) by.set(k, { run: k, label: runLabel(x.lineage), spans: [] })
      by.get(k).spans.push(x)
    }
    return [...by.values()]
  }, [spans])

  useEffect(() => {
    let dead = false
    async function loadScoped() {
      const [statsRes, spansRes] = await Promise.all([
        apiFetch(scopedUrl('/api/stats', scope)),
        apiFetch(scopedUrl('/api/spans?limit=20&with_calls=1', scope)),
      ])
      if (dead) return
      if (!statsRes.ok || !spansRes.ok) {
        const st = !statsRes.ok ? statsRes.status : spansRes.status
        setScoped({ stats: null, spans: [], error: st === 404 ? '404 not found' : `HTTP ${st}` })
        setSelectedSpanId(null)
        return
      }
      const [s, sp] = [await statsRes.json(), await spansRes.json()]
      if (dead) return
      setScoped({ stats: s, spans: Array.isArray(sp) ? sp : [], error: '' })
      setSelectedSpanId(Array.isArray(sp) && sp.length ? firstWithCalls(sp) : null)
    }
    async function load() {
      const [statsRes, spansRes] = await Promise.all([
        apiFetch('/api/stats'),
        apiFetch('/api/spans?limit=20&with_calls=1'),
      ])
      if (statsRes.ok) {
        const s = await statsRes.json()
        setStats(s)
        // Build mock trend from history if available
        if (s.quality_history) {
          setTrendData(s.quality_history)
        }
      }
      if (spansRes.ok) {
        const sp = await spansRes.json()
        setSpans(sp)
        if (sp.length > 0) setSelectedSpanId(firstWithCalls(sp))
      }
    }
    if (counted) setScoped({ stats: null, spans: [], error: '' })
    const run = counted ? loadScoped : load
    const stop = pollWhileVisible(() => run().catch(() => {}), 30000)  // first read now; paused while hidden; one read in flight
    return () => { dead = true; stop() }
  }, [key])

  useEffect(() => {
    if (!selectedSpanId) { setSpanCalls([]); return }
    async function loadCalls() {
      setLoadingCalls(true)
      const res = await apiFetch(`/api/spans/${selectedSpanId}/calls`)
      if (res.ok) setSpanCalls(await res.json())
      setLoadingCalls(false)
    }
    loadCalls()
  }, [selectedSpanId])

  // A scope with no telemetry packet has no averages: the SQL defaults (quality 1.0) must not be shown as figures.
  const noPackets = counted && !!stats && stats.total_calls === 0
  const radarData = buildRadarData(noPackets ? null : stats)

  // Build trend from spans as fallback
  const lineTrend = trendData.length > 0
    ? trendData
    : spans.slice().reverse().map((s, i) => ({
        name: `Span ${i + 1}`,
        quality: +(s.avg_quality ?? 0).toFixed(3),
        compression: +(s.avg_compression ?? 0).toFixed(3),
      }))

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Quality Metrics</h1>}
      chips={<><InfoTip label="What the quality scores measure" testid="quality-honesty-tip">{HEURISTIC_NOTE} {HALLUCINATION_NOTE}</InfoTip> <StoryTip story={checksStory(stats)} testid="checks-story" /></>}>
      <ScopeBar scope={scope} setScope={setScope} view={ANALYTIC_VIEW} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        rangeNote="The summary covers the last 24 hours; the per-span list shows the newest spans."
        note={counted ? `Telemetry packets and spans recorded for ${scopedWhat(scope.kind)}, over their whole life; a subagent run is counted with its parent.` : 'This is an overall total: the last 24 hours across all runs. Pick a run or Session ID to see where the figures come from.'} />
      {counted && scoped.error ? <div className="text-xs text-red-400 font-mono" data-testid="quality-scope-error">{scopeMiss(scope.kind, scoped.error, 'quality figures')}</div> : null}

      {/* Top row: Radar + summary stats */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
          <h3 className="text-sm font-semibold text-gray-400 mb-3">Quality Radar</h3>
          {!stats ? (
            <LoadingSkeleton rows={4} />
          ) : radarData.every(d => d.value === 0) ? (
            <div className="text-center py-12 text-gray-600">No quality data yet</div>
          ) : (
            <ResponsiveContainer width="100%" height={260}>
              <RadarChart data={radarData}>
                <PolarGrid stroke="#243044" />
                <PolarAngleAxis dataKey="metric" tick={{ fill: '#6b7280', fontSize: 11 }} />
                <Radar
                  name="Quality"
                  dataKey="value"
                  stroke="#3b82f6"
                  fill="#3b82f6"
                  fillOpacity={0.25}
                />
              </RadarChart>
            </ResponsiveContainer>
          )}
        </div>

        <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
          <h3 className="text-sm font-semibold text-gray-400 mb-3">Summary</h3>
          {!stats ? (
            counted && scoped.error ? <div className="text-center py-8 text-gray-600">No data available</div> : <LoadingSkeleton rows={4} />
          ) : noPackets ? (
            <div className="text-center py-8 text-gray-500" data-testid="quality-no-packets">No data available: no telemetry packet was recorded for these runs, so there is no quality average to show.</div>
          ) : (
            <div className="space-y-3">
              {[
                { label: 'Avg Quality Score', value: stats.avg_quality?.toFixed(4), color: 'text-blue-400' },
                { label: 'Avg Compression Ratio', value: `${stats.avg_compression?.toFixed(3)}×`, color: 'text-green-400' },
                { label: 'Total Tokens Saved', value: stats.tokens_saved?.toLocaleString(), color: 'text-yellow-400' },
                { label: 'Total Calls', value: stats.total_calls?.toLocaleString(), color: 'text-cyan-400' },
                { label: 'Completeness', value: stats.completeness?.toFixed(3) ?? '—', color: 'text-purple-400' },
                { label: 'Redundancy Removed', value: stats.redundancy_removed?.toFixed(3) ?? '—', color: 'text-pink-400' },
              ].map(row => (
                <div key={row.label} className="flex justify-between items-center py-1 border-b border-cc-border last:border-0">
                  <span className="text-sm text-gray-400">{row.label}</span>
                  <span className={`text-sm font-semibold ${row.color}`}>{row.value ?? '—'}</span>
                </div>
              ))}
              <p className="text-xs text-gray-500" data-testid="quality-score-meaning">Quality is how much of the original content was kept after compression: 1.0 means nothing was cut.</p>
            </div>
          )}
        </div>
      </div>

      {/* Quality trend */}
      <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
        <h3 className="text-sm font-semibold text-gray-400 mb-3">Quality Trend</h3>
        {lineTrend.length < 2 ? (
          <div className="text-center py-8 text-gray-600">Not enough data for trend</div>
        ) : (
          <ResponsiveContainer width="100%" height={220}>
            <LineChart data={lineTrend}>
              <CartesianGrid strokeDasharray="3 3" stroke="#243044" />
              <XAxis dataKey="name" tick={{ fill: '#6b7280', fontSize: 11 }} />
              <YAxis domain={[0, 1]} tick={{ fill: '#6b7280', fontSize: 11 }} />
              <Tooltip
                contentStyle={{ backgroundColor: '#131a2b', border: '1px solid #243044', borderRadius: 8 }}
                labelStyle={{ color: '#9ca3af' }}
                itemStyle={{ color: '#e5e7eb' }}
              />
              <Legend wrapperStyle={{ color: '#9ca3af', fontSize: 12 }} />
              <Line type="monotone" dataKey="quality" stroke="#3b82f6" dot={false} strokeWidth={2} name="Quality" />
              <Line type="monotone" dataKey="compression" stroke="#22c55e" dot={false} strokeWidth={2} name="Compression" />
            </LineChart>
          </ResponsiveContainer>
        )}
      </div>

      {counted && !scoped.error ? <RunsBehind scope={scope} metric="telemetry" testid="quality-runs-behind" title={`Runs behind these figures (${scopedWhat(scope.kind)})`} /> : null}

      {/* Per-span breakdown */}
      <div className="bg-cc-surface rounded-xl border border-cc-border">
        <div className="px-4 py-3 border-b border-cc-border flex items-center gap-4">
          <h3 className="text-sm font-semibold text-gray-400">Per-Span Quality</h3>
          <select
            className="bg-cc-surface-2 border border-cc-border text-gray-300 text-xs rounded px-2 py-1 focus:outline-none focus:border-cc-accent"
            value={selectedSpanId || ''}
            onChange={e => setSelectedSpanId(e.target.value)}
          >
            {spanGroups.map(g => (
              <optgroup key={g.run} label={g.label}>
                {g.spans.map(s => {
                  const id = s.span_id || s.id
                  return <option key={id} value={id}>{spanOptionLabel(s)}</option>
                })}
              </optgroup>
            ))}
          </select>
          {selectedSpan ? (
            <span className="text-xs text-gray-500">
              {spanLineage(selectedSpan)}
              {selectedSpan.lineage?.run_id ? <> · <Link to={`/runs/${selectedSpan.lineage.run_id}`} className="text-cyan-300 hover:underline">Open the run →</Link></> : null}
            </span>
          ) : null}
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-gray-500 uppercase">
                <th className="px-4 py-2">#</th>
                <th className="px-4 py-2">Source</th>
                <th className="px-4 py-2">Quality</th>
                <th className="px-4 py-2">Compression</th>
                <th className="px-4 py-2">Tokens In</th>
                <th className="px-4 py-2">Tokens Out</th>
                <th className="px-4 py-2">Saved</th>
                <th className="px-4 py-2">Latency</th>
              </tr>
            </thead>
            <tbody className="text-gray-300 divide-y divide-cc-border">
              {loadingCalls ? (
                <tr><td colSpan={8} className="px-4 py-8 text-center text-gray-600">Loading…</td></tr>
              ) : spanCalls.length === 0 ? (
                <tr><td colSpan={8} className="px-4 py-8 text-center text-gray-600">No call data</td></tr>
              ) : spanCalls.map((c, i) => (
                <tr key={i} className="hover:bg-white/5">
                  <td className="px-4 py-2 text-gray-500">{i + 1}</td>
                  <td className="px-4 py-2">
                    <span className="px-2 py-0.5 text-xs rounded-full bg-white/10">
                      {c.source_type || c.role || '—'}
                    </span>
                  </td>
                  <td className="px-4 py-2">
                    <span className={`font-medium ${c.quality_score >= 0.8 ? 'text-green-400' : c.quality_score >= 0.5 ? 'text-yellow-400' : 'text-red-400'}`}>
                      {c.quality_score?.toFixed(3) ?? '—'}
                    </span>
                  </td>
                  <td className="px-4 py-2">{c.compression_ratio?.toFixed(3) ?? '—'}×</td>
                  <td className="px-4 py-2">{(c.input_tokens ?? c.tokens_in)?.toLocaleString() ?? '—'}</td>
                  <td className="px-4 py-2">{(c.output_tokens ?? c.tokens_out)?.toLocaleString() ?? '—'}</td>
                  <td className="px-4 py-2 text-green-400">{(c.tokens_saved ?? ((c.input_tokens ?? 0) - (c.output_tokens ?? 0)))?.toLocaleString() ?? '—'}</td>
                  <td className="px-4 py-2">{c.latency_ms != null ? `${c.latency_ms}ms` : '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </PageFrame>
  )
}
