import { ReadinessChip, ReadinessFilter } from '../components/ds/Readiness'
import { filterByReadiness } from '../ds/readiness'
import { useState, useEffect, useCallback, useMemo, Fragment } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import { paramAgent } from '../ds/costStory'
import { apiFetch } from '../api'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { BarChart, Bar, AreaChart, Area, LineChart, Line, PieChart, Pie, Cell, XAxis, YAxis, Tooltip, ResponsiveContainer, Legend } from 'recharts'
import { fmtTokens } from '../runsShared'
import { keepWhileRefreshing } from '../ds/keepWhileRefreshing'
import StoryTip from '../components/ds/StoryTip'
import { agentsStory } from '../ds/tabStories'
import { llmKinds, hasKinds, fmtKindsLine, kindRows, contentOf, fmtContent, fmtCompressionUsd, CONTENT_NOTE, COMPRESSION_USD_NOTE, LEGACY_1H_NOTE } from '../tokenKinds'
import PageFrame from '../components/ds/PageFrame'

function ConfirmModal({ open, title, message, onConfirm, onCancel }) {
  if (!open) return null
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center" onClick={onCancel}>
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />
      <div className="relative glass-card p-6 max-w-sm w-full mx-4 animate-fade-in" onClick={e => e.stopPropagation()}>
        <div className="text-red-400 text-lg mb-2">&#9888;</div>
        <div className="text-gray-200 text-sm font-bold mb-1">{title}</div>
        <div className="text-gray-500 text-xs font-mono mb-5">{message}</div>
        <div className="flex gap-2 justify-end">
          <button onClick={onCancel}
            className="px-4 py-2 text-xs font-mono text-gray-400 bg-white/5 border border-white/10 rounded-lg hover:bg-white/10 transition-colors">
            Cancel
          </button>
          <button onClick={onConfirm}
            className="px-4 py-2 text-xs font-mono text-red-300 bg-red-500/10 border border-red-500/20 rounded-lg hover:bg-red-500/20 transition-colors">
            Delete
          </button>
        </div>
      </div>
    </div>
  )
}

const TIME_RANGES = [
  { label: '1h', value: 1 },
  { label: '6h', value: 6 },
  { label: '24h', value: 24 },
  { label: '7d', value: 168 },
  { label: '30d', value: 720 },
]

const STATUS_TABS = [
  { key: 'all', label: 'All Runs' },
  { key: 'live', label: 'Live' },
  { key: 'completed', label: 'Completed' },
  { key: 'failed', label: 'Failed' },
]

// Tool performance inside a run: a summary line, then one row per tool call.
function ToolRows({ tools }) {
  if (!tools.length) {
    return (
      <tr className="text-[11px] text-gray-600 bg-black/20">
        <td></td>
        <td colSpan={14} className="pl-8 py-1">No tool calls in this run</td>
      </tr>
    )
  }
  const done = tools.filter(t => t.duration_ms != null)
  const total = done.reduce((sum, t) => sum + t.duration_ms, 0)
  const mean = done.length ? total / done.length : 0
  const slowest = done.reduce((m, t) => Math.max(m, t.duration_ms), 0)
  const fmt = ms => (ms > 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms)} ms`)
  return (
    <>
      <tr className="text-[11px] text-cyan-300/80 bg-black/20">
        <td></td>
        <td colSpan={14} className="pl-8 py-1 font-mono">
          {tools.length} tool call{tools.length === 1 ? '' : 's'} · total {fmt(total)} · mean {fmt(mean)} · slowest {fmt(slowest)}
        </td>
      </tr>
      {tools.map(t => (
        <tr key={t.span_id} className="text-[11px] text-gray-400 bg-black/20">
          <td></td>
          <td colSpan={2} className="pl-8 font-mono text-gray-300">↳ {t.name}</td>
          <td colSpan={12} className="text-right text-gray-500">
            {t.duration_ms != null ? fmt(t.duration_ms) : 'running'}
            {t.duration_ms != null && total > 0 && (
              <span className="ml-3 text-gray-600">{Math.round(t.duration_ms / total * 100)}% of tool time</span>
            )}
          </td>
        </tr>
      ))}
    </>
  )
}

// "System 82 · Domain 64 · User 90" for the Prompts cell hover (— when a kind is unscored).
function promptScoresTitle(scores) {
  const s = scores || {}
  return [['system', 'System'], ['domain', 'Domain'], ['user', 'User']]
    .map(([k, label]) => `${label} ${s[k] ?? '—'}`).join(' · ')
}

export default function AgentAnalytics() {
  const navigate = useNavigate()
  const { debouncedEventCount } = useStore(useShallow(s => ({ debouncedEventCount: s.debouncedEventCount })))
  const [data, setData] = useState(null)
  const [hours, setHours] = useState(24)
  // an agent link (ds/entityLinks: /cost/agents?agent=<id>) opens the page filtered to that agent
  const { search: locSearch } = useLocation()
  const [agentFilter, setAgentFilter] = useState(() => paramAgent(locSearch))
  const [statusTab, setStatusTab] = useState('all')
  const [search, setSearch] = useState('')
  const [readinessWant, setReadinessWant] = useState('')  // task readiness filter ('' = all)
  const [sortBy, setSortBy] = useState('start_time')
  const [deleteTarget, setDeleteTarget] = useState(null) // {span_id, agent_id}
  const [lineage, setLineage] = useState([])
  const [expandedRuns, setExpandedRuns] = useState(() => new Set())

  const handleDelete = useCallback(() => {
    if (!deleteTarget) return
    apiFetch(`/api/spans/${deleteTarget.span_id}`, { method: 'DELETE' })
      .then(() => {
        setData(prev => prev ? { ...prev, runs: prev.runs.filter(x => x.span_id !== deleteTarget.span_id) } : prev)
        if (window.ccToast) window.ccToast('Run deleted', 'success')
        setDeleteTarget(null)
      })
  }, [deleteTarget])
  const [sortDir, setSortDir] = useState('desc')
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    const params = new URLSearchParams({ hours, agent_id: agentFilter })
    apiFetch(`/api/agent-analytics?${params}`)
      .then(r => r.ok ? r.json() : null)
      .then(d => { setData(prev => keepWhileRefreshing(prev, d)); setLoading(false) })   // a failed refresh keeps the page, an identical one re-renders nothing
      .catch(() => setLoading(false))
    apiFetch(`/api/analytics/lineage?hours=${hours}`)
      .then(r => r.ok ? r.json() : [])
      .then(l => setLineage(prev => keepWhileRefreshing(prev, l)))
      .catch(() => {})
  }, [hours, agentFilter, debouncedEventCount])

  // conversation → run → tool, from the Rust lineage tree
  const { conversationOf, toolsByRun } = useMemo(() => {
    const conversationOf = {}
    const toolsByRun = {}
    const walk = (node, conv) => {
      if (node.kind === 'conversation') conv = node
      if (node.kind === 'run') {
        conversationOf[node.span_id] = conv
        toolsByRun[node.span_id] = node.children.filter(c => c.kind === 'tool')
      }
      node.children.forEach(c => walk(c, conv))
    }
    lineage.forEach(n => walk(n, null))
    return { conversationOf, toolsByRun }
  }, [lineage])

  const toggleRun = (spanId) => setExpandedRuns(prev => {
    const next = new Set(prev)
    next.has(spanId) ? next.delete(spanId) : next.add(spanId)
    return next
  })

  // One representative run span per conversation, so a preview of the
  // actual first user message can be fetched once per conversation (not
  // once per run) — lets you tell "Conversation 462168e3" apart from
  // "Conversation f3287922" by what was actually asked, instead of by an
  // opaque hex id.
  const conversationRunSpan = useMemo(() => {
    const map = {}
    for (const r of (data?.runs || [])) {
      const conv = conversationOf[r.span_id]
      if (conv && !map[conv.span_id]) map[conv.span_id] = r.span_id
    }
    return map
  }, [data, conversationOf])

  const [conversationPreviews, setConversationPreviews] = useState({})

  useEffect(() => {
    const toFetch = Object.entries(conversationRunSpan).filter(([convId]) => !(convId in conversationPreviews))
    toFetch.forEach(([convId, runSpanId]) => {
      apiFetch(`/api/spans/${runSpanId}/messages`)
        .then(r => r.ok ? r.json() : [])
        .then(calls => {
          const userMsg = calls.find(c => c.source_name === 'user_message' && c.original_preview)
            || calls.find(c => c.original_preview)
          const preview = userMsg ? userMsg.original_preview.replace(/\s+/g, ' ').trim().slice(0, 100) : ''
          setConversationPreviews(prev => ({ ...prev, [convId]: preview }))
        })
        .catch(() => setConversationPreviews(prev => ({ ...prev, [convId]: '' })))
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationRunSpan])

  // Skeleton
  if (loading) {
    return (
      <div className="p-6 space-y-6 animate-fade-in" role="status" aria-live="polite" aria-label="Loading analytics data" data-agent-filter={agentFilter || undefined}>
        <div className="grid grid-cols-4 gap-4">
          {[...Array(8)].map((_, i) => (
            <div key={i} className="stat-card"><div className="skeleton h-8 w-20 mb-2" /><div className="skeleton h-3 w-16" /></div>
          ))}
        </div>
        <div className="glass-card p-4 h-64"><div className="skeleton h-full w-full" /></div>
        <div className="glass-card p-4 h-96"><div className="skeleton h-full w-full" /></div>
        <div className="glass-card overflow-hidden">
          <div className="p-3 space-y-3">
            {[...Array(5)].map((_, i) => (
              <div key={i} className="flex gap-4 items-center">
                <div className="skeleton h-4 w-16" />
                <div className="skeleton h-4 w-20" />
                <div className="skeleton h-4 w-24 flex-1" />
                <div className="skeleton h-4 w-16" />
                <div className="skeleton h-4 w-12" />
                <div className="skeleton h-4 w-20" />
              </div>
            ))}
          </div>
        </div>
      </div>
    )
  }

  if (!data) return <div className="text-gray-500 p-8 text-sm font-mono">No analytics data available.</div>

  // Filter + categorize runs
  const allRuns = filterByReadiness(data.runs || [], readinessWant).filter(r => {
    if (!search) return true
    const q = search.toLowerCase()
    return r.agent_id?.toLowerCase().includes(q) || r.span_id?.toLowerCase().includes(q)
  })

  const liveRuns = allRuns.filter(r => r.is_active)
  const completedRuns = allRuns.filter(r => !r.is_active && !r.has_error)
  const failedRuns = allRuns.filter(r => r.has_error)

  const displayRuns = statusTab === 'live' ? liveRuns
    : statusTab === 'completed' ? completedRuns
    : statusTab === 'failed' ? failedRuns
    : allRuns

  // Sort
  const sortedRuns = [...displayRuns].sort((a, b) => {
    const av = a[sortBy] ?? 0
    const bv = b[sortBy] ?? 0
    return sortDir === 'asc' ? (av > bv ? 1 : -1) : (av < bv ? 1 : -1)
  })

  // Plain computation (not a hook): this sits after the loading early-return.
  const groups = new Map()
  for (const r of sortedRuns) {
    const conv = conversationOf[r.span_id]
    const key = conv ? conv.span_id : 'none'
    if (!groups.has(key)) groups.set(key, { key, conversation: conv || null, runs: [] })
    groups.get(key).runs.push(r)
  }
  const groupedRuns = [...groups.values()]

  const toggleSort = (col) => {
    if (sortBy === col) setSortDir(d => d === 'asc' ? 'desc' : 'asc')
    else { setSortBy(col); setSortDir('desc') }
  }

  const t = data.totals || {}

  const tabCounts = {
    all: allRuns.length,
    live: liveRuns.length,
    completed: completedRuns.length,
    failed: failedRuns.length,
  }

  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">Agent Runs<StoryTip story={agentsStory(t, hours)} testid="agents-story" /></h1>}
      actions={
        <>
          <div className="flex gap-0.5 bg-white/3 rounded-lg p-0.5">
            {TIME_RANGES.map(tr => (
              <button key={tr.value} onClick={() => setHours(tr.value)}
                className={`px-3 py-1 text-[11px] rounded-md font-mono transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                  hours === tr.value ? 'bg-cyan-500/15 text-cyan-400' : 'text-gray-500 hover:text-gray-300'
                }`}>
                {tr.label}
              </button>
            ))}
          </div>
          <select value={agentFilter} onChange={e => setAgentFilter(e.target.value)}
            className="bg-white/3 border border-white/5 rounded-lg px-3 py-1.5 text-[11px] text-gray-300 font-mono focus-ring disabled:opacity-50 disabled:cursor-not-allowed">
            <option value="">All agents</option>
            {(data.agents || []).map(a => <option key={a} value={a}>{a}</option>)}
          </select>
        </>
      }
    >

      {/* ── Stat Cards: LLM usage (per kind) and cost ── */}
      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-5 xl:grid-cols-10 gap-3">
        {[
          { label: 'Runs', value: t.runs, color: 'text-cyan-400' },
          { label: 'Calls', value: t.calls, color: 'text-blue-400' },
          ...kindRows(t, 'llm_').map(k => ({
            label: k.key === 'cache_write' ? 'Cache write' : k.label,
            value: hasKinds(t, 'llm_') ? fmtTokens(k.tokens) : '—',
            sub: k.key === 'cache_write' && llmKinds(t, 'llm_').cacheWrite1h > 0
              ? `5m ${fmtTokens(llmKinds(t, 'llm_').cacheWrite5m)} / 1h ${fmtTokens(llmKinds(t, 'llm_').cacheWrite1h)}` : null,
            title: k.usd != null ? `$${k.usd.toFixed(2)} of the LLM cost` : 'LLM tokens from the provider\'s usage',
            color: k.key === 'output' ? 'text-cyan-400' : 'text-gray-300',
          })),
          { label: 'Total input (incl. cache)', value: hasKinds(t, 'llm_') ? fmtTokens(t.llm_total_input_tokens) : '—',
            title: 'Uncached input + cache read + cache write. Output is separate.', color: 'text-gray-300' },
          { label: 'LLM Cost', value: t.llm_cost != null ? `$${t.llm_cost.toFixed(2)}` : '—', color: 'text-gray-200',
            title: kindRows(t, 'llm_').map(k => `${k.label}: $${(k.usd || 0).toFixed(2)}`).join('\n') + '\n' + LEGACY_1H_NOTE },
          { label: 'Saved by Cache', value: t.cache_savings != null ? `$${t.cache_savings.toFixed(2)} (${t.cache_savings_pct}%)` : '—', color: 'text-green-400',
            title: 'Cost without prompt caching minus the actual cost' },
          { label: 'Cache Hit', value: t.cache_hit_rate != null ? `${Math.round(t.cache_hit_rate * 100)}%` : '—', color: 'text-cyan-400',
            title: 'Cache read / total input' },
        ].map(s => (
          <div key={s.label} className="stat-card" title={s.title}>
            <div className={`stat-value ${s.color}`}>{s.value}</div>
            <div className="stat-label">{s.label}</div>
            {s.sub && <div className="text-[10px] text-gray-500 font-mono">{s.sub}</div>}
          </div>
        ))}
      </div>

      {/* ── AQ compression: content sizes (not LLM tokens) and one $ estimate ── */}
      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3">
        {[
          { label: 'Content before → after AQ', value: fmtContent(contentOf(t).before, contentOf(t).after), title: CONTENT_NOTE, color: 'text-gray-300' },
          { label: 'AQ compression', value: `${t.savings_pct || 0}%`, title: CONTENT_NOTE, color: 'text-green-400' },
          { label: 'AQ compression $ (est.)', value: fmtCompressionUsd(t), title: COMPRESSION_USD_NOTE, color: 'text-green-400' },
          { label: 'PII', value: t.total_pii || 0, color: t.total_pii > 0 ? 'text-yellow-400' : 'text-green-400' },
        ].map(s => (
          <div key={s.label} className="stat-card" title={s.title}>
            <div className={`stat-value ${s.color}`}>{s.value}</div>
            <div className="stat-label">{s.label}</div>
          </div>
        ))}
      </div>

      {/* ── Mini Charts ── */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        <div className="glass-card p-4">
          <div className="text-[10px] text-gray-500 uppercase tracking-widest font-bold mb-2">Activity</div>
          <div style={{height: 120}}>
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={data.timeline || []}>
                <XAxis dataKey="time" tick={{fontSize:8, fill:'#4b5563'}}
                  tickFormatter={v => v ? new Date(v).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'}) : ''} />
                <YAxis tick={{fontSize:8, fill:'#4b5563'}} />
                <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'10px'}} />
                <Area isAnimationActive={false} type="monotone" dataKey="tokens" stroke="#06b6d4" fill="rgba(6,182,212,0.1)" name="Content before AQ" />
                <Area isAnimationActive={false} type="monotone" dataKey="saved" stroke="#22c55e" fill="rgba(34,197,94,0.1)" name="Removed by AQ" />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>
        <div className="glass-card p-4">
          <div className="text-[10px] text-gray-500 uppercase tracking-widest font-bold mb-2">Savings Trend</div>
          <div style={{height: 120}}>
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={(data.runs || []).slice().reverse().map((r, i) => ({
                run: i + 1, savings: r.savings_pct || 0, quality: (r.avg_quality || 1) * 100,
              }))}>
                <XAxis dataKey="run" tick={{fontSize:8, fill:'#4b5563'}} />
                <YAxis domain={[0, 100]} tick={{fontSize:8, fill:'#4b5563'}} />
                <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'10px'}} />
                <Line isAnimationActive={false} type="monotone" dataKey="savings" stroke="#22c55e" strokeWidth={2} dot={false} name="Savings %" />
                <Line isAnimationActive={false} type="monotone" dataKey="quality" stroke="#a855f7" strokeWidth={2} dot={false} name="Quality %" />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>
        <div className="glass-card p-4">
          <div className="text-[10px] text-gray-500 uppercase tracking-widest font-bold mb-2" title={CONTENT_NOTE}>AQ content: kept vs removed</div>
          <div style={{height: 120}} className="flex items-center justify-center">
            {(() => {
              const c = contentOf(t)
              const pieData = [
                { name: 'Content after AQ', value: c.after, fill: '#06b6d4' },
                { name: 'Removed by AQ', value: c.saved, fill: '#22c55e' },
              ]
              if (c.before === 0) pieData.push({ name: 'No data', value: 1, fill: '#374151' })
              return (
                <ResponsiveContainer width="100%" height="100%">
                  <PieChart>
                    <Pie isAnimationActive={false} data={pieData} dataKey="value" cx="50%" cy="50%" innerRadius={30} outerRadius={48} paddingAngle={2}>
                      {pieData.map((e, i) => <Cell key={i} fill={e.fill} />)}
                    </Pie>
                    <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'10px'}} />
                  </PieChart>
                </ResponsiveContainer>
              )
            })()}
          </div>
        </div>
      </div>

      {/* ── Status Tabs + Search ── */}
      <div className="flex items-center justify-between">
        <div className="flex gap-0.5 bg-white/3 rounded-lg p-0.5">
          {STATUS_TABS.map(tab => (
            <button key={tab.key} onClick={() => setStatusTab(tab.key)}
              className={`flex items-center gap-1.5 px-3 py-1.5 text-[11px] rounded-md font-mono transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                statusTab === tab.key ? 'bg-cyan-500/15 text-cyan-400' : 'text-gray-500 hover:text-gray-300'
              }`}>
              {tab.key === 'live' && <span className={`w-1.5 h-1.5 rounded-full ${tabCounts.live > 0 ? 'bg-green-400 animate-pulse' : 'bg-gray-600'}`} />}
              {tab.label}
              <span className="text-[10px] text-gray-600 font-mono">{tabCounts[tab.key]}</span>
            </button>
          ))}
        </div>
        <input placeholder="Search agent or span ID..." value={search} onChange={e => setSearch(e.target.value)}
          className="bg-white/3 border border-white/5 rounded-lg px-3 py-1.5 text-[11px] text-gray-300 font-mono placeholder-gray-600 w-64 focus-ring focus:ring-2 focus:ring-cyan-500/30 focus:ring-offset-0" />
        <ReadinessFilter value={readinessWant} onChange={setReadinessWant} />
      </div>

      {/* ── Runs Table ── */}
      {sortedRuns.length > 0 ? (
        <div className="glass-card overflow-hidden">
          <table className="w-full enterprise-table" role="table">
            <thead>
              <tr>
                {[
                  { key: 'status', label: 'Status', sortable: false },
                  { key: 'agent_id', label: 'Agent' },
                  { key: 'call_count', label: 'Calls' },
                  { key: 'content_before_cc_tokens', label: 'Content before → after AQ', title: CONTENT_NOTE + ' Estimated (char/4 heuristic).' },
                  { key: 'savings_pct', label: 'AQ Saved', title: 'AgentQila compression. Estimated (char/4 heuristic), not Claude\'s real tokenizer' },
                  { key: 'llm_total_input_tokens', label: 'LLM input (incl. cache)', sortTitle: 'Uncached input + cache read + cache write, from the provider\'s usage. Hover a cell for each kind.' },
                  { key: 'llm_output_tokens', label: 'LLM output', sortTitle: 'Output tokens from the provider\'s usage' },
                  { key: 'llm_cost', label: 'LLM Cost', sortTitle: 'Actual cost from the provider\'s usage, each kind at its own price' },
                  { key: 'cache_savings', label: 'Cache Saved', sortTitle: 'Money saved by prompt caching (vs. no cache)' },
                  { key: 'prompt_min_score', label: 'Prompts', sortTitle: 'Lowest of the system / domain / user prompt scores' },
                  { key: 'total_pii', label: 'PII' },
                  { key: 'avg_quality', label: 'Quality' },
                  { key: 'duration_ms', label: 'Duration' },
                  { key: 'start_time', label: 'Started' },
                  { key: 'actions', label: '', sortable: false },
                ].map(col => (
                  <th key={col.key} scope="col" title={col.title || col.sortTitle}
                    className={col.sortable !== false ? 'cursor-pointer hover:text-gray-300' : ''}
                    onClick={() => col.sortable !== false && toggleSort(col.key)}
                    aria-sort={col.sortable !== false ? (sortBy === col.key ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none') : undefined}>
                    {col.label}{col.title ? <sup className="text-[9px] text-gray-500 ml-0.5">~</sup> : ''} {col.sortable !== false && sortBy === col.key ? (sortDir === 'asc' ? '\u2191' : '\u2193') : ''}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {groupedRuns.map(group => (
                <Fragment key={group.key}>
                  {group.conversation && (
                    <tr className="bg-white/[0.02]">
                      <td colSpan={15} className="text-[11px] font-mono text-cyan-300/80 py-1.5">
                        Conversation {group.conversation.span_id.slice(0, 8)} · {group.runs.length} run{group.runs.length === 1 ? '' : 's'}
                        {conversationPreviews[group.conversation.span_id] && (
                          <span className="ml-3 text-gray-500 font-normal italic" title={conversationPreviews[group.conversation.span_id]}>
                            "{conversationPreviews[group.conversation.span_id]}"
                          </span>
                        )}
                      </td>
                    </tr>
                  )}
                  {group.runs.map(r => (
                <Fragment key={r.span_id}>
                <tr key={r.span_id}
                  className={`cursor-pointer transition-colors hover:bg-cyan-500/5 ${r.status === 'active' ? 'bg-green-500/3' : ''}`}
                  onClick={() => navigate(`/agent-run?span=${r.span_id}`)}>
                  <td>
                    {r.status === 'active' ? (
                      <span className="badge badge-success" title="Doing work right now">
                        <span className="w-1.5 h-1.5 rounded-full bg-green-400 animate-pulse" /> Live
                      </span>
                    ) : r.status === 'idle' ? (
                      <span className="badge badge-warning" title="Process is alive but has had no activity recently">
                        <span className="w-1.5 h-1.5 rounded-full bg-yellow-400" /> Idle
                      </span>
                    ) : r.has_error ? (
                      <span className="badge badge-error">Failed</span>
                    ) : (
                      <span className="badge badge-neutral">Done</span>
                    )}
                    {r.cache_misses > 0 && (
                      <span className={`ml-1.5 text-[11px] font-mono ${r.cache_alert ? 'text-yellow-400' : 'text-gray-500'}`}
                        role="img" aria-label={`${r.cache_misses} cache misses`}
                        title={`${r.cache_misses} prompt-cache miss${r.cache_misses === 1 ? '' : 'es'} cost $${r.cache_miss_cost.toFixed(2)}\n`
                          + Object.entries(r.cache_miss_causes || {}).map(([c, n]) => `${c} ×${n}`).join('\n')
                          + (r.cache_alert ? '' : '\n(explained by proxy restart or idle time)')
                          + ((r.cache_advice || []).length ? '\n\nTo avoid:\n' + r.cache_advice.map(a => '• ' + a).join('\n') : '')}>
                        ⚠ {r.cache_misses}
                      </span>
                    )}
                    {(r.ask_first_action === 'would_ask' || r.ask_first_action === 'asked') && (
                      <span className="ml-1.5 text-[11px] font-mono text-yellow-400" role="img" aria-label="Ask-first flagged this request"
                        title={r.ask_first_action === 'asked' ? 'Ask-first asked for clarification' : 'Ask-first would have asked for clarification (shadow mode)'}>?</span>
                    )}
                    <ReadinessChip readiness={r.readiness} />
                  </td>
                  <td className="text-gray-200 font-bold">
                    {(toolsByRun[r.span_id] || []).length > 0 && (
                      <button
                        onClick={(e) => { e.stopPropagation(); toggleRun(r.span_id) }}
                        className="mr-2 text-gray-500 hover:text-cyan-300 text-[11px]"
                        title="Show tool calls in this run"
                      >
                        {expandedRuns.has(r.span_id) ? '▾' : '▸'} {toolsByRun[r.span_id].length}
                      </button>
                    )}
                    {r.agent_id || 'unknown'}
                    {r.metadata?.llm_model && r.metadata.llm_model !== 'default' && (
                      <span className="ml-2 text-[10px] text-purple-400/60">{r.metadata.llm_model}</span>
                    )}
                  </td>
                  <td>{r.call_count || 0}</td>
                  <td className="text-gray-500" title={CONTENT_NOTE}>{fmtContent(contentOf(r).before, contentOf(r).after)}</td>
                  <td title={r.compression_usd_saved != null ? `${fmtCompressionUsd(r)} est. — ${COMPRESSION_USD_NOTE}` : ''}>
                    <span className={r.savings_pct > 20 ? 'text-green-400 font-bold' : r.savings_pct > 0 ? 'text-green-400' : 'text-gray-600'}>
                      {r.savings_pct || 0}%
                    </span>
                  </td>
                  <td title={hasKinds(r, 'llm_') ? fmtKindsLine(r, 'llm_') : 'No LLM usage recorded'}>
                    {hasKinds(r, 'llm_') ? fmtTokens(r.llm_total_input_tokens) : <span className="text-gray-600">—</span>}
                  </td>
                  <td className="text-cyan-400">
                    {hasKinds(r, 'llm_') ? fmtTokens(r.llm_output_tokens) : <span className="text-gray-600">—</span>}
                  </td>
                  <td className="text-gray-300" title={r.llm_calls ? `${r.llm_calls} LLM calls\n` + kindRows(r, 'llm_').map(k => `${k.label}: $${(k.usd || 0).toFixed(2)}`).join('\n') : 'No LLM usage recorded'}>
                    {r.llm_cost != null ? `$${r.llm_cost.toFixed(2)}` : <span className="text-gray-600">—</span>}
                  </td>
                  <td title={r.cost_without_cache != null ? `$${r.cost_without_cache.toFixed(2)} without cache · ${Math.round((r.cache_hit_rate || 0) * 100)}% cache hit` : ''}>
                    {r.cache_savings != null ? (
                      <span className={r.cache_savings < 0 ? 'text-red-400' : 'text-green-400 font-bold'}>
                        ${r.cache_savings.toFixed(2)} <span className="font-normal text-green-400/60">({r.cache_savings_pct}%)</span>
                      </span>
                    ) : <span className="text-gray-600">—</span>}
                  </td>
                  <td title={r.prompt_min_score != null ? promptScoresTitle(r.prompt_scores) : 'Not scored'}>
                    {r.prompt_min_score != null
                      ? <span className={r.prompt_min_score < 60 ? 'text-yellow-400 font-bold' : 'text-gray-300'}>{r.prompt_min_score}</span>
                      : <span className="text-gray-600">—</span>}
                  </td>
                  <td>
                    <span className={r.total_pii > 0 ? 'text-yellow-400' : 'text-gray-600'}>{r.total_pii || 0}</span>
                  </td>
                  <td className="text-purple-400">{(r.avg_quality || 1).toFixed(3)}</td>
                  <td className="text-gray-500">
                    {r.status === 'active' ? (
                      <span className="text-green-400 animate-pulse text-[11px]">running...</span>
                    ) : r.status === 'idle' ? (
                      <span className="text-yellow-400 text-[11px]">idle</span>
                    ) : r.duration_ms > 1000 ? `${(r.duration_ms / 1000).toFixed(1)}s` : `${(r.duration_ms || 0).toFixed(0)}ms`}
                  </td>
                  <td className="text-gray-500 text-[11px]">
                    {r.start_time ? new Date(r.start_time).toLocaleString([], { month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', second:'2-digit' }) : ''}
                  </td>
                  <td>
                    <button
                      onClick={(e) => {
                        e.stopPropagation()
                        setDeleteTarget({ span_id: r.span_id, agent_id: r.agent_id })
                      }}
                      className="text-gray-700 hover:text-red-400 transition-colors text-xs px-1.5 py-0.5 rounded hover:bg-red-500/10"
                      title="Delete this run"
                    >
                      ✕
                    </button>
                  </td>
                </tr>
                {expandedRuns.has(r.span_id) && <ToolRows tools={toolsByRun[r.span_id] || []} />}
                </Fragment>
                  ))}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="flex flex-col items-center justify-center py-20 text-center">
          <div className="w-12 h-12 rounded-full border-2 border-gray-800 flex items-center justify-center text-gray-700 text-lg mb-4">
            {statusTab === 'live' ? '\u25CE' : statusTab === 'failed' ? '\u2717' : '\u25CB'}
          </div>
          <div className="text-gray-400 text-sm font-medium mb-1">
            {statusTab === 'live' ? 'No agents running' : statusTab === 'failed' ? 'No failed runs' : 'No agent runs found'}
          </div>
          <div className="text-gray-600 text-xs">
            {statusTab === 'live' ? 'Start an agent with AgentQila to see live data' : 'Run an agent to see data here'}
          </div>
        </div>
      )}

      <ConfirmModal
        open={!!deleteTarget}
        title="Delete Agent Run"
        message={deleteTarget ? `This will permanently delete run "${deleteTarget.agent_id}" (${deleteTarget.span_id.slice(0,8)}...) and all its telemetry data.` : ''}
        onConfirm={handleDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </PageFrame>
  )
}
