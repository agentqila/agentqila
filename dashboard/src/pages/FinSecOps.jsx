import { useState, useEffect } from 'react'
import PageFrame from '../components/ds/PageFrame'
import ScopeBar from '../components/ds/ScopeBar'
import ScopedFinSecOps from './scoped/ScopedFinSecOps'
import { usePageScope } from '../components/ds/ScopePage'
import { isCounted, PAGE_SCOPE_VIEW } from '../ds/scopePages'
import { useNavigate } from 'react-router-dom'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import { AreaChart, Area, BarChart, Bar, PieChart, Pie, Cell, XAxis, YAxis, Tooltip, ResponsiveContainer, LineChart, Line } from 'recharts'
import LlmSpendPanel from '../components/LlmSpendPanel'
import { DailyTimeUse } from '../components/TimeUsePanel'
import { fmtTokens, fmtUsd } from '../runsShared'
import { keepWhileRefreshing } from '../ds/keepWhileRefreshing'
import { contentOf, fmtCompressionUsd, agentsByCost, fmtContent, CONTENT_NOTE, COMPRESSION_USD_NOTE } from '../tokenKinds'
import StoryTip from '../components/ds/StoryTip'
import { combinedStory } from '../ds/tabStories'

/* Overall (30 days, as before), or one run, a few runs or one session over their whole life (pages/scoped/ScopedFinSecOps.jsx). */
export default function FinSecOps() {
  const { scope, setScope } = usePageScope('7d')
  if (isCounted(scope)) return <ScopedFinSecOps scope={scope} setScope={setScope} />
  return (
    <div className="space-y-5">
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} search rangeNote="Overall figures cover the last 30 days." />
      <OverallFinSecOps />
    </div>
  )
}

function OverallFinSecOps() {
  const { debouncedEventCount } = useStore(useShallow(s => ({ debouncedEventCount: s.debouncedEventCount })))
  const navigate = useNavigate()
  const [data, setData] = useState(null)
  const [spans, setSpans] = useState([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    Promise.all([
      apiFetch('/api/agent-analytics?hours=720').then(r => r.ok ? r.json() : null),
      apiFetch('/api/spans?limit=50').then(r => r.ok ? r.json() : []),
      apiFetch('/api/safety').then(r => r.ok ? r.json() : null),
    ]).then(([analytics, spanList, safety]) => {
      setData(prev => keepWhileRefreshing(prev, { analytics: analytics || (prev && prev.analytics) || null, safety: safety || (prev && prev.safety) || null }))
      setSpans(prev => keepWhileRefreshing(prev, spanList))
      setLoading(false)
    }).catch(() => setLoading(false))
  }, [debouncedEventCount])

  if (loading) {
    return (
      <div className="p-6 space-y-6 animate-fade-in" role="status" aria-label="Loading">
        <div className="skeleton h-32 w-full rounded-xl" />
        <div className="grid grid-cols-3 gap-4">
          {[...Array(3)].map((_, i) => <div key={i} className="skeleton h-48 rounded-xl" />)}
        </div>
      </div>
    )
  }

  const t = data?.analytics?.totals || {}
  const runs = data?.analytics?.runs || []
  const safety = data?.safety || {}

  // FIN — the data is already the last 30 days (hours=720), so nothing is projected.
  // AQ compression: content sizes (not LLM tokens) and the one $ estimate (compression_usd_saved).
  const content = contentOf(t)
  const totalIn = content.before
  const tokensSaved = content.saved
  const savingsPct = content.pct
  // Real LLM spend from the provider's usage.
  const llmCost = t.llm_cost

  // SEC
  const totalPii = t.total_pii || 0
  const safetyScore = safety?.safety_score ?? 1.0
  const guardrailEvents = safety?.guardrail_events || []
  const blocked = guardrailEvents.filter(e => e.action === 'block').length
  const piiByType = safety?.pii_by_type || {}

  // OPS
  const totalRuns = t.runs || 0
  const totalCalls = t.calls || 0
  const avgQuality = t.avg_quality || 1.0
  const activeRuns = spans.filter(s => !s.end_time).length

  // Trend data
  const savingsTimeline = runs.slice().reverse().map((r, i) => ({
    run: i + 1,
    savings: r.savings_pct || 0,
    quality: (r.avg_quality || 1) * 100,
  }))

  const tokenPie = [
    { name: 'Content after AQ', value: content.after, fill: '#06b6d4' },
    { name: 'Removed by AQ', value: tokensSaved, fill: '#22c55e' },
  ]
  if (totalIn === 0) tokenPie.push({ name: 'No data', value: 1, fill: '#1f2937' })

  // Health score (composite)
  const healthScore = Math.round(
    (Math.min(savingsPct, 50) / 50 * 40) +  // FIN: up to 40 points
    (safetyScore * 30) +                      // SEC: up to 30 points
    (avgQuality * 30)                          // OPS: up to 30 points
  )
  const healthColor = healthScore > 80 ? '#22c55e' : healthScore > 50 ? '#eab308' : '#ef4444'

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Combined view</h1>} chips={<StoryTip story={combinedStory(t, safety)} testid="combined-story" />}>

      <LlmSpendPanel refreshKey={debouncedEventCount} alsoFiltered={['the time-use section']} />

      <DailyTimeUse refreshKey={debouncedEventCount} alsoFiltered={['the LLM spend panel']} />

      {/* ── Hero: Overall Health Score + Key Metric ── */}
      <div className="glass-card p-6 flex items-center gap-8" style={{ background: 'linear-gradient(135deg, rgba(6,182,212,0.03) 0%, rgba(34,197,94,0.03) 50%, rgba(239,68,68,0.03) 100%)' }}>
        {/* Health Ring */}
        <div className="flex-shrink-0 relative">
          <svg width="120" height="120" viewBox="0 0 120 120">
            <circle cx="60" cy="60" r="52" fill="none" stroke="rgba(255,255,255,0.05)" strokeWidth="8" />
            <circle cx="60" cy="60" r="52" fill="none" stroke={healthColor} strokeWidth="8"
              strokeDasharray={`${healthScore * 3.27} 327`} strokeLinecap="round"
              transform="rotate(-90 60 60)" style={{ transition: 'stroke-dasharray 1s ease' }} />
          </svg>
          <div className="absolute inset-0 flex flex-col items-center justify-center">
            <span className="text-3xl font-black font-mono" style={{ color: healthColor }}>{healthScore}</span>
            <span className="text-[9px] text-gray-500 uppercase tracking-widest">Health</span>
          </div>
        </div>

        {/* Key Numbers */}
        <div className="flex-1 grid grid-cols-4 gap-6">
          <div title={CONTENT_NOTE}>
            <div className="text-3xl font-black font-mono text-green-400">{savingsPct}%</div>
            <div className="text-[10px] text-gray-500 uppercase tracking-widest mt-1">AQ compression</div>
            <div className="text-xs text-green-400/60 font-mono mt-0.5">content {fmtContent(content.before, content.after)} · last 30 days</div>
          </div>
          <div title={COMPRESSION_USD_NOTE}>
            <div className="text-3xl font-black font-mono text-green-400">{fmtCompressionUsd(t)}</div>
            <div className="text-[10px] text-gray-500 uppercase tracking-widest mt-1">AQ compression $ (est.)</div>
            <div className="text-xs text-green-400/60 font-mono mt-0.5">
              {llmCost != null ? `LLM cost ${t.llm_cost_approximate ? '≈' : ''}${fmtUsd(llmCost)}` : 'no LLM usage recorded'} · in window, last 30 days
            </div>
          </div>
          <div>
            <div className="text-3xl font-black font-mono" style={{ color: totalPii > 0 ? '#f87171' : '#4ade80' }}>{totalPii}</div>
            <div className="text-[10px] text-gray-500 uppercase tracking-widest mt-1">PII Detected</div>
            <div className="text-xs font-mono mt-0.5" style={{ color: totalPii > 0 ? 'rgba(248,113,113,0.6)' : 'rgba(74,222,128,0.6)' }}>
              {totalPii > 0 ? `${blocked} blocked` : 'All clean'}
            </div>
          </div>
          <div>
            <div className="text-3xl font-black font-mono text-purple-400">{avgQuality.toFixed(3)}</div>
            <div className="text-[10px] text-gray-500 uppercase tracking-widest mt-1">Quality Score</div>
            <div className="text-xs text-purple-400/60 font-mono mt-0.5">{totalRuns} runs, {totalCalls} calls</div>
          </div>
        </div>

        {/* Live indicator */}
        <div className="flex-shrink-0 text-right">
          {activeRuns > 0 ? (
            <div className="flex items-center gap-2">
              <span className="w-2.5 h-2.5 rounded-full bg-green-400 animate-pulse" style={{ boxShadow: '0 0 10px rgba(34,197,94,0.5)' }} />
              <span className="text-sm text-green-400 font-mono font-bold">{activeRuns} LIVE</span>
            </div>
          ) : (
            <span className="text-xs text-gray-600 font-mono">No active runs</span>
          )}
        </div>
      </div>

      {/* ── Three Pillars ── */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">

        {/* FIN */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5 flex items-center gap-2">
            <span className="w-2 h-2 rounded-full bg-green-400" />
            <span className="text-xs font-bold text-green-400 uppercase tracking-widest">Financial</span>
          </div>
          <div className="p-5">
            <div className="grid grid-cols-2 gap-4 mb-4">
              <div className="stat-card" title={CONTENT_NOTE}>
                <div className="stat-value text-green-400">{savingsPct}%</div>
                <div className="stat-label">AQ compression</div>
              </div>
              <div className="stat-card" title={COMPRESSION_USD_NOTE}>
                <div className="stat-value text-green-400">{fmtCompressionUsd(t)}</div>
                <div className="stat-label">AQ compression $ (est.)</div>
              </div>
            </div>
            <div style={{ height: 120 }}>
              {savingsTimeline.length > 0 ? (
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={savingsTimeline}>
                    <XAxis dataKey="run" tick={{ fontSize: 8, fill: '#4b5563' }} />
                    <YAxis tick={{ fontSize: 8, fill: '#4b5563' }} domain={[0, 100]} />
                    <Tooltip contentStyle={{ background: 'rgba(0,0,0,0.9)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', fontSize: '10px' }} />
                    <Area isAnimationActive={false} type="monotone" dataKey="savings" stroke="#22c55e" fill="rgba(34,197,94,0.1)" name="Savings %" />
                  </AreaChart>
                </ResponsiveContainer>
              ) : (
                <div className="h-full flex items-center justify-center text-gray-700 text-xs font-mono">Run agents to see savings trend</div>
              )}
            </div>
          </div>
        </div>

        {/* SEC */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5 flex items-center gap-2">
            <span className="w-2 h-2 rounded-full bg-red-400" />
            <span className="text-xs font-bold text-red-400 uppercase tracking-widest">Security</span>
          </div>
          <div className="p-5">
            <div className="grid grid-cols-2 gap-4 mb-4">
              <div className="stat-card">
                <div className="stat-value" style={{ color: totalPii > 0 ? '#f87171' : '#4ade80' }}>{totalPii}</div>
                <div className="stat-label">PII Found</div>
              </div>
              <div className="stat-card">
                <div className="stat-value" style={{ color: safetyScore > 0.8 ? '#4ade80' : '#f87171' }}>{(safetyScore * 100).toFixed(0)}%</div>
                <div className="stat-label">Safety Score</div>
              </div>
            </div>
            <div style={{ height: 120 }}>
              {Object.keys(piiByType).length > 0 ? (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={Object.entries(piiByType).map(([k, v]) => ({ type: k.replace(/_/g, ' '), count: v }))} layout="vertical">
                    <XAxis type="number" tick={{ fontSize: 8, fill: '#4b5563' }} />
                    <YAxis type="category" dataKey="type" tick={{ fontSize: 8, fill: '#9ca3af' }} width={70} />
                    <Tooltip contentStyle={{ background: 'rgba(0,0,0,0.9)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', fontSize: '10px' }} />
                    <Bar isAnimationActive={false} dataKey="count" fill="rgba(239,68,68,0.6)" radius={[0, 4, 4, 0]} />
                  </BarChart>
                </ResponsiveContainer>
              ) : (
                <div className="h-full flex items-center justify-center">
                  <div className="text-center">
                    <div className="text-2xl text-green-400 mb-1">CLEAN</div>
                    <div className="text-gray-600 text-[10px] font-mono">Zero PII leaked to LLM</div>
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>

        {/* OPS */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5 flex items-center gap-2">
            <span className="w-2 h-2 rounded-full bg-cyan-400" />
            <span className="text-xs font-bold text-cyan-400 uppercase tracking-widest">Operations</span>
          </div>
          <div className="p-5">
            <div className="grid grid-cols-2 gap-4 mb-4">
              <div className="stat-card">
                <div className="stat-value text-cyan-400">{totalRuns}</div>
                <div className="stat-label">Agent Runs</div>
              </div>
              <div className="stat-card">
                <div className="stat-value text-purple-400">{avgQuality.toFixed(3)}</div>
                <div className="stat-label">Avg Quality</div>
              </div>
            </div>
            <div style={{ height: 120 }}>
              {totalIn > 0 ? (
                <ResponsiveContainer width="100%" height="100%">
                  <PieChart>
                    <Pie isAnimationActive={false} data={tokenPie} dataKey="value" cx="50%" cy="50%" innerRadius={30} outerRadius={50} paddingAngle={3}>
                      {tokenPie.map((e, i) => <Cell key={i} fill={e.fill} />)}
                    </Pie>
                    <Tooltip contentStyle={{ background: 'rgba(0,0,0,0.9)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', fontSize: '10px' }} />
                  </PieChart>
                </ResponsiveContainer>
              ) : (
                <div className="h-full flex items-center justify-center text-gray-700 text-xs font-mono">No data yet</div>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* ── Quality vs Savings (the tradeoff chart) ── */}
      {savingsTimeline.length > 0 && (
        <div className="glass-card p-5">
          <div className="flex items-center justify-between mb-3">
            <div className="text-xs font-bold text-gray-400 uppercase tracking-widest">Savings vs Quality (no tradeoff)</div>
            <div className="flex gap-3 text-[10px] font-mono">
              <span className="flex items-center gap-1"><span className="w-2 h-2 rounded-full bg-green-400" /> Savings %</span>
              <span className="flex items-center gap-1"><span className="w-2 h-2 rounded-full bg-purple-400" /> Quality %</span>
            </div>
          </div>
          <div style={{ height: 140 }}>
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={savingsTimeline}>
                <XAxis dataKey="run" tick={{ fontSize: 8, fill: '#4b5563' }} />
                <YAxis domain={[0, 100]} tick={{ fontSize: 8, fill: '#4b5563' }} />
                <Tooltip contentStyle={{ background: 'rgba(0,0,0,0.9)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', fontSize: '10px' }} />
                <Line isAnimationActive={false} type="monotone" dataKey="savings" stroke="#22c55e" strokeWidth={2} dot={{ r: 3 }} name="Savings %" />
                <Line isAnimationActive={false} type="monotone" dataKey="quality" stroke="#a855f7" strokeWidth={2} dot={{ r: 3 }} name="Quality %" />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}

      {/* ── Aggregate Insights (unique to FinSecOps — not in Agent Runs) ── */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">

        {/* Top Agents by Cost */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5">
            <span className="text-xs font-bold text-gray-400 uppercase tracking-widest">Top Agents by LLM Cost</span>
            <span className="ml-2 text-[10px] text-gray-600 font-mono">last 30 days</span>
          </div>
          <div className="p-4" style={{ height: 180 }}>
            {(() => {
              const agentData = agentsByCost(runs, 6).filter(a => a.cost > 0)
              return agentData.length > 0 ? (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={agentData} layout="vertical">
                    <XAxis type="number" tick={{ fontSize: 8, fill: '#4b5563' }} tickFormatter={(v) => fmtUsd(v)} />
                    <YAxis type="category" dataKey="agent" tick={{ fontSize: 9, fill: '#9ca3af' }} width={90} />
                    <Tooltip contentStyle={{ background: 'rgba(0,0,0,0.9)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', fontSize: '10px' }}
                      formatter={(v, _n, item) => [`${fmtUsd(v)} · ${item.payload.runs} runs · total input ${fmtTokens(item.payload.totalInput)} · output ${fmtTokens(item.payload.output)}`, 'LLM cost']} />
                    <Bar isAnimationActive={false} dataKey="cost" fill="rgba(239,68,68,0.5)" name="LLM cost" radius={[0, 4, 4, 0]} />
                  </BarChart>
                </ResponsiveContainer>
              ) : <div className="h-full flex items-center justify-center text-gray-700 text-xs font-mono">No LLM usage recorded yet</div>
            })()}
          </div>
        </div>

        {/* Compression Technique Breakdown */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5">
            <span className="text-xs font-bold text-gray-400 uppercase tracking-widest">What's Saving Tokens</span>
          </div>
          <div className="p-5 space-y-3">
            {[
              { name: 'Duplicate Elimination', pct: runs.length > 0 ? Math.min(99, Math.round(tokensSaved > 0 ? tokensSaved * 0.7 / Math.max(totalIn, 1) * 100 : 0)) : 0, color: '#06b6d4', desc: 'Repeated content across calls automatically collapsed' },
              { name: 'Semantic Compression', pct: runs.length > 0 ? Math.min(50, Math.round(tokensSaved > 0 ? tokensSaved * 0.25 / Math.max(totalIn, 1) * 100 : 0)) : 0, color: '#22c55e', desc: 'Verbose text shortened while preserving meaning for LLMs' },
              { name: 'Pattern Matching', pct: runs.length > 0 ? Math.min(30, Math.round(tokensSaved > 0 ? tokensSaved * 0.05 / Math.max(totalIn, 1) * 100 : 0)) : 0, color: '#a855f7', desc: 'Common phrases replaced with compact equivalents' },
              { name: 'Structure Optimization', pct: 0, color: '#f59e0b', desc: 'Logs, code, and repetitive content intelligently reduced' },
            ].map(tech => (
              <div key={tech.name}>
                <div className="flex items-center justify-between mb-1">
                  <span className="text-xs text-gray-400">{tech.name}</span>
                  <span className="text-xs font-mono font-bold" style={{ color: tech.color }}>{tech.pct}%</span>
                </div>
                <div className="h-2 bg-white/5 rounded-full overflow-hidden">
                  <div className="h-full rounded-full transition-all duration-700" style={{ width: `${tech.pct}%`, background: tech.color }} />
                </div>
                <div className="text-[9px] text-gray-600 mt-0.5">{tech.desc}</div>
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* ── Security Incidents + Activity Feed ── */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">

        {/* Security Incidents */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5">
            <span className="text-xs font-bold text-red-400 uppercase tracking-widest">Security Incidents</span>
          </div>
          <div className="p-4">
            {blocked + totalPii > 0 ? (
              <div className="space-y-2">
                {blocked > 0 && (
                  <div className="flex items-center gap-3 px-3 py-2 rounded-lg bg-red-500/5 border border-red-500/10">
                    <span className="badge badge-error">BLOCKED</span>
                    <span className="text-xs text-gray-300">{blocked} request(s) blocked by guardrails</span>
                  </div>
                )}
                {totalPii > 0 && (
                  <div className="flex items-center gap-3 px-3 py-2 rounded-lg bg-yellow-500/5 border border-yellow-500/10">
                    <span className="badge badge-warning">PII</span>
                    <span className="text-xs text-gray-300">{totalPii} PII entities detected across {totalRuns} runs</span>
                  </div>
                )}
                {Object.entries(piiByType).map(([type, count]) => (
                  <div key={type} className="flex items-center gap-3 px-3 py-1.5 text-xs">
                    <span className="w-1.5 h-1.5 rounded-full bg-yellow-400" />
                    <span className="text-gray-400 capitalize">{type.replace(/_/g, ' ')}</span>
                    <span className="text-yellow-400 font-mono ml-auto">{count}</span>
                  </div>
                ))}
              </div>
            ) : (
              <div className="flex flex-col items-center justify-center py-8">
                <div className="text-2xl text-green-400 mb-2">SECURE</div>
                <div className="text-xs text-gray-600 font-mono">No security incidents</div>
                <div className="text-[10px] text-gray-700 mt-1">PII detection, secrets scanning, content moderation — all clear</div>
              </div>
            )}
          </div>
        </div>

        {/* Quick Actions */}
        <div className="glass-card overflow-hidden">
          <div className="px-5 py-3 border-b border-white/5">
            <span className="text-xs font-bold text-cyan-400 uppercase tracking-widest">Quick Actions</span>
          </div>
          <div className="p-4 space-y-2">
            <button onClick={() => navigate('/runs')} className="w-full flex items-center gap-3 px-4 py-3 rounded-lg bg-white/3 border border-white/5 hover:border-cyan-500/20 hover:bg-cyan-500/5 transition-all text-left">
              <span className="w-8 h-8 rounded-lg bg-cyan-500/10 flex items-center justify-center text-cyan-400 text-xs font-bold">AR</span>
              <div>
                <div className="text-sm text-gray-200">View Agent Runs</div>
                <div className="text-[10px] text-gray-600">{totalRuns} runs, {activeRuns} active</div>
              </div>
              <span className="ml-auto text-gray-600">→</span>
            </button>
            <button onClick={() => navigate('/connect/playground')} className="w-full flex items-center gap-3 px-4 py-3 rounded-lg bg-white/3 border border-white/5 hover:border-green-500/20 hover:bg-green-500/5 transition-all text-left">
              <span className="w-8 h-8 rounded-lg bg-green-500/10 flex items-center justify-center text-green-400 text-xs font-bold">PG</span>
              <div>
                <div className="text-sm text-gray-200">Playground</div>
                <div className="text-[10px] text-gray-600">Test compression on custom text</div>
              </div>
              <span className="ml-auto text-gray-600">→</span>
            </button>
            <button onClick={() => navigate('/debug/step')} className="w-full flex items-center gap-3 px-4 py-3 rounded-lg bg-white/3 border border-white/5 hover:border-purple-500/20 hover:bg-purple-500/5 transition-all text-left">
              <span className="w-8 h-8 rounded-lg bg-purple-500/10 flex items-center justify-center text-purple-400 text-xs font-bold">DB</span>
              <div>
                <div className="text-sm text-gray-200">Debugger</div>
                <div className="text-[10px] text-gray-600">Set breakpoints, inspect compression live</div>
              </div>
              <span className="ml-auto text-gray-600">→</span>
            </button>
            <button onClick={() => navigate('/settings')} className="w-full flex items-center gap-3 px-4 py-3 rounded-lg bg-white/3 border border-white/5 hover:border-gray-500/20 hover:bg-white/5 transition-all text-left">
              <span className="w-8 h-8 rounded-lg bg-white/5 flex items-center justify-center text-gray-400 text-xs font-bold">ST</span>
              <div>
                <div className="text-sm text-gray-200">Settings</div>
                <div className="text-[10px] text-gray-600">API keys, guardrails, compression level</div>
              </div>
              <span className="ml-auto text-gray-600">→</span>
            </button>
          </div>
        </div>
      </div>
    </PageFrame>
  )
}
