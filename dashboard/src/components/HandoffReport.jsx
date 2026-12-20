import React, { useState, useMemo } from 'react'
import InfoTip from './ds/InfoTip'
import { num, arr } from './traceShared'

/* helpers (all defensive: any field may be missing; num/arr are the shared copies) */

function fmtCost(v) {
  const n = num(v)
  if (n > 0 && n < 0.001) return '<$0.001'
  if (n >= 1) return '$' + n.toFixed(2)
  return '$' + n.toFixed(3)
}

function fmtTokens(v) {
  const n = num(v)
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M'
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k'
  return String(Math.round(n))
}

function fmtDur(s) {
  const n = num(s)
  if (n < 1) return n > 0 ? '<1s' : '0s'
  const t = Math.round(n)
  if (t < 60) return t + 's'
  if (t < 3600) return Math.floor(t / 60) + 'm ' + (t % 60) + 's'
  return Math.floor(t / 3600) + 'h ' + Math.floor((t % 3600) / 60) + 'm'
}

function parseT(ts) {
  if (!ts) return NaN
  const t = Date.parse(ts)
  return isFinite(t) ? t : NaN
}

function fmtClock(ts) {
  const t = typeof ts === 'number' ? ts : parseT(ts)
  if (isNaN(t)) return '-'
  return new Date(t).toLocaleTimeString('en-US', { hour12: false })
}

function fmtModified(sec) {
  const n = num(sec)
  if (!n) return '-'
  return new Date(n * 1000).toLocaleString('en-US', {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
  })
}

// Longest shared directory of all file paths, used to show session-relative paths
function commonDir(paths) {
  const parts = paths
    .filter((p) => typeof p === 'string' && p)
    .map((p) => p.replace(/\\/g, '/').split('/').slice(0, -1))
  if (!parts.length) return ''
  let pre = parts[0]
  for (const p of parts.slice(1)) {
    let i = 0
    while (i < pre.length && i < p.length && pre[i] === p[i]) i++
    pre = pre.slice(0, i)
  }
  return pre.join('/')
}

function relPath(file, root) {
  if (typeof file !== 'string') return ''
  const f = file.replace(/\\/g, '/')
  if (root && f.startsWith(root + '/')) return f.slice(root.length + 1)
  return f
}

const COLORS = {
  cacheRead: '#22d3ee',
  cacheWrite: '#f59e0b',
  input: '#a855f7',
  output: '#10b981',
}

// The main agent's id in the report; unlinked subagents also have no parent.
const isMainAgent = (a) => !!a && a.agent === 'main'

function StatCard({ label, value, sub }) {
  return (
    <div className="glass-card p-4">
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{label}</div>
      <div className="text-2xl font-bold text-white mt-1 font-mono">{value}</div>
      {sub ? <div className="text-[10px] text-gray-500 mt-1 font-mono">{sub}</div> : null}
    </div>
  )
}

function Empty({ children }) {
  return <div className="text-xs text-gray-500 font-mono py-4 text-center">{children}</div>
}

export { num, arr, fmtModified, Empty }

/* The handoff report of one transcript (Rust handoff_report JSON). agentRuns maps transcript agent id ->
   proxy run ({run_id, cost_usd, ...}); when given, the agent table shows proxy cost and rows open that agent. */
export default function HandoffReport({ data, agentRuns = null, onAgentClick = null }) {
  const [showCode, setShowCode] = useState(false)
  const [filter, setFilter] = useState('')
  const proxyOf = (id) => (agentRuns && agentRuns[id]) || null

  const report = (data && data.report) || {}
  const sessionAgents = arr(data && data.session && data.session.agents)
  const agents = arr(report.agents)
  const handoffs = arr(report.handoffs)
  const stale = arr(report.stale)  // the API lists handoffs, stale reads and agents newest first
  const costs = arr(report.costs)
  // A transcript with no handoffs: one message instead of three empty sections.
  const noHandoffs = !handoffs.length && !stale.length && !costs.length

  const labelOf = useMemo(() => {
    const m = {}
    sessionAgents.forEach((a) => { m[a.id] = a.label || a.id })
    agents.forEach((a) => { if (a.label) m[a.agent] = a.label })
    return (id) => m[id] || id || '?'
  }, [sessionAgents, agents])

  const root = useMemo(
    () => commonDir([...handoffs.map((h) => h.file), ...costs.map((c) => c.file), ...stale.map((s) => s.file)]),
    [handoffs, costs, stale]
  )

  const depthOf = useMemo(() => {
    const parent = {}
    agents.forEach((a) => { parent[a.agent] = a.parent })
    return (id) => {
      let d = 0
      let cur = parent[id]
      while (cur && d < 8) { d++; cur = parent[cur] }
      return d
    }
  }, [agents])

  const sortedAgents = useMemo(() => [...agents].sort((a, b) => num(b.cost) - num(a.cost)), [agents])
  const totalCost = agents.reduce((s, a) => s + num(a.cost), 0)
  const maxCost = Math.max(0, ...agents.map((a) => num(a.cost)))
  const subs = agents.filter((a) => !isMainAgent(a))
  const maxDur = Math.max(0, ...subs.map((a) => num(a.duration_s)))
  const longestSub = subs.find((a) => maxDur > 0 && num(a.duration_s) === maxDur)
  const maxSubCost = Math.max(0, ...subs.map((a) => num(a.cost)))
  const priciestSub = subs.find((a) => maxSubCost > 0 && num(a.cost) === maxSubCost)

  const main = agents.find(isMainAgent)
  const wall = main ? num(main.duration_s) : 0

  // Costs are priced per usage row in Rust (cost_* components sum to cost)
  const sum = (k) => agents.reduce((t, a) => t + num(a[k]), 0)
  const split = [
    { key: 'cacheRead', label: 'Cache read', tokens: sum('cache_read_tokens'), cost: sum('cost_cache_read') },
    { key: 'cacheWrite', label: 'Cache write', tokens: sum('cache_write_tokens'), cost: sum('cost_cache_write') },
    { key: 'input', label: 'Uncached input', tokens: sum('input_tokens'), cost: sum('cost_input') },
    { key: 'output', label: 'Output', tokens: sum('output_tokens'), cost: sum('cost_output') },
  ]
  const write1h = sum('cache_write_1h_tokens')
  const splitTotal = split.reduce((s, x) => s + x.cost, 0)

  const docCount = handoffs.filter((h) => h.kind !== 'code').length
  const codeCount = handoffs.length - docCount

  const shownHandoffs = handoffs
    .filter((h) => showCode || h.kind !== 'code')
    .filter((h) => !filter || relPath(h.file, root).toLowerCase().includes(filter.toLowerCase()))

  const timeline = useMemo(() => {
    const rows = agents
      .map((a) => ({ a, s: parseT(a.start), e: parseT(a.end) }))
      .filter((r) => !isNaN(r.s) && !isNaN(r.e))
    if (!rows.length) return null
    const t0 = Math.min(...rows.map((r) => r.s))
    const t1 = Math.max(...rows.map((r) => r.e))
    return { rows, t0, span: Math.max(t1 - t0, 1) }
  }, [agents])

  return (
    <>
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
      <StatCard label="Agents" value={agents.length} />
      <StatCard label="Total cost" value={fmtCost(totalCost)} />
      <StatCard label="Wall time" value={fmtDur(wall)} sub="main agent span, includes idle" />
      <StatCard label="Handoffs" value={handoffs.length} sub={`${docCount} documents / ${codeCount} code`} />
      <StatCard label="Stale reads" value={stale.length} />
      <StatCard label="Longest subagent" value={longestSub ? fmtDur(longestSub.duration_s) : '-'} sub={longestSub ? `${longestSub.label || longestSub.agent} · span (includes idle)` : 'no subagents'} />
      <StatCard label="Costliest subagent" value={priciestSub ? fmtCost(priciestSub.cost) : '-'} sub={priciestSub ? priciestSub.label || priciestSub.agent : 'no subagents'} />
    </div>

    <div className="glass-card p-4">
      <h3 className="text-sm font-bold text-white mb-3">Session cost split</h3>
      {splitTotal > 0 ? (
        <>
          <div className="flex h-4 rounded overflow-hidden bg-white/5">
            {split.map((x) => (
              <div key={x.key} title={`${x.label}: ${fmtCost(x.cost)}`}
                style={{ width: `${(x.cost / splitTotal) * 100}%`, background: COLORS[x.key] }} />
            ))}
          </div>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 mt-3">
            {split.map((x) => (
              <div key={x.key} className="text-xs font-mono">
                <div className="flex items-center gap-1.5 text-gray-400">
                  <span className="inline-block w-2 h-2 rounded-sm" style={{ background: COLORS[x.key] }} />
                  {x.label}
                </div>
                <div className="text-white">{fmtCost(x.cost)} <span className="text-gray-500">({((x.cost / splitTotal) * 100).toFixed(0)}%)</span></div>
                <div className="text-gray-500">{fmtTokens(x.tokens)} tokens</div>
                {x.key === 'cacheWrite' && write1h > 0 ? (
                  <div className="text-gray-600" title="1-hour cache writes cost 2x input, 5-minute writes 1.25x">
                    {fmtTokens(write1h)} at 1h rate
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        </>
      ) : <Empty>No usage recorded</Empty>}
    </div>

    <div className="glass-card p-4 overflow-x-auto">
      <h3 className="text-sm font-bold text-white mb-3">Agents <span className="text-gray-500 font-normal text-xs">(sorted by cost)</span></h3>
      {!sortedAgents.length ? <Empty>No agents</Empty> : (
        <table className="w-full text-xs font-mono">
          <thead>
            <tr className="text-gray-500 text-left border-b border-white/5">
              <th className="py-1 pr-3">Agent</th><th className="pr-3">Model</th>
              <th className="pr-3 text-right">Duration</th><th className="pr-3 text-right">Turns</th>
              <th className="pr-3 text-right">Tools</th>
              <th className="pr-3 text-right">Cache read</th><th className="pr-3 text-right">Cache write</th>
              <th className="pr-3 text-right">Input</th><th className="pr-3 text-right">Output</th>
              <th className="pr-3 text-right">Cost</th>{agentRuns ? <th className="pr-3 text-right">Proxy cost</th> : null}<th className="w-32">Share</th>
            </tr>
          </thead>
          <tbody>
            {sortedAgents.map((a) => {
              const isMain = isMainAgent(a)
              const share = totalCost > 0 ? num(a.cost) / totalCost : 0
              const topCost = maxCost > 0 && num(a.cost) === maxCost
              const topDur = !isMain && maxDur > 0 && num(a.duration_s) === maxDur
              const depth = depthOf(a.agent)
              return (
                <tr key={a.agent} className={`border-b border-white/5 text-gray-300 ${proxyOf(a.agent) && onAgentClick ? 'cursor-pointer hover:bg-white/5' : ''}`} onClick={() => { const p = proxyOf(a.agent); if (p && onAgentClick) onAgentClick(p.run_id) }}>
                  <td className="py-1.5 pr-3 max-w-[16rem] truncate" style={{ paddingLeft: depth * 12 }} title={a.label}>
                    {depth > 0 ? <span className="text-gray-600">{'└ '}</span> : null}{a.label || a.agent}
                  </td>
                  <td className="pr-3 text-gray-500">{(a.model || '?').replace('claude-', '')}</td>
                  <td className={`pr-3 text-right whitespace-nowrap ${topDur ? 'text-amber-300 font-bold' : ''}`}>
                    {fmtDur(a.duration_s)}<span className="text-gray-600">{isMain ? ' wall' : ' span'}</span>
                  </td>
                  <td className="pr-3 text-right">{num(a.turns)}</td>
                  <td className="pr-3 text-right">{num(a.tool_calls)}</td>
                  <td className="pr-3 text-right">{fmtTokens(a.cache_read_tokens)}</td>
                  <td className="pr-3 text-right">{fmtTokens(a.cache_write_tokens)}</td>
                  <td className="pr-3 text-right">{fmtTokens(a.input_tokens)}</td>
                  <td className="pr-3 text-right">{fmtTokens(a.output_tokens)}</td>
                  <td className={`pr-3 text-right ${topCost ? 'text-cyan-300 font-bold' : ''}`}>{fmtCost(a.cost)}</td>
                  {agentRuns ? <td className="pr-3 text-right">{proxyOf(a.agent) ? fmtCost(proxyOf(a.agent).cost_usd) : '-'}</td> : null}
                  <td>
                    <div className="flex items-center gap-1">
                      <div className="h-2 flex-1 bg-white/5 rounded overflow-hidden">
                        <div className="h-full bg-cyan-500" style={{ width: `${share * 100}%` }} />
                      </div>
                      <span className="text-gray-500 w-9 text-right">{(share * 100).toFixed(0)}%</span>
                    </div>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
      <div className="text-[10px] text-gray-600 mt-2">Highlighted: longest subagent duration (amber), highest cost (cyan). <InfoTip label="About durations and cache pricing">Durations are first-to-last timestamp spans and include idle gaps (the main agent's is session wall time). Cache writes are priced at 1.25x input (5-minute cache) or 2x input (1-hour cache) per call.</InfoTip></div>
    </div>

    <div className="glass-card p-4">
      <h3 className="text-sm font-bold text-white mb-3">Agent timeline</h3>
      {!timeline ? <Empty>No timestamps available</Empty> : (
        <div className="space-y-1">
          {timeline.rows.map(({ a, s, e }) => {
            const left = ((s - timeline.t0) / timeline.span) * 100
            const width = Math.max(((e - s) / timeline.span) * 100, 0.5)
            return (
              <div key={a.agent} className="flex items-center gap-2 text-[10px] font-mono">
                <div className="w-40 shrink-0 truncate text-gray-400" title={a.label}>{a.label || a.agent}</div>
                <div className="relative flex-1 h-4 bg-white/5 rounded">
                  <div className="absolute top-0 h-4 rounded"
                    title={`${fmtClock(a.start)} - ${fmtClock(a.end)} (${fmtDur(a.duration_s)})`}
                    style={{ left: `${left}%`, width: `${Math.min(width, 100 - left)}%`, background: isMainAgent(a) ? '#6366f1' : '#06b6d4', opacity: 0.8 }} />
                </div>
              </div>
            )
          })}
          <div className="flex justify-between text-[10px] text-gray-600 font-mono pl-[10.5rem]">
            <span>{fmtClock(timeline.t0)}</span>
            <span>{fmtClock(timeline.t0 + timeline.span)}</span>
          </div>
        </div>
      )}
    </div>

    {noHandoffs ? (
      <div className="glass-card p-4">
        <h3 className="text-sm font-bold text-white mb-3">Handoffs</h3>
        <Empty>This session passed no files between agents</Empty>
      </div>
    ) : <>
    <div className="glass-card p-4 overflow-x-auto">
      <div className="flex items-center justify-between mb-3 gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white">Handoffs</h3>
        <div className="flex items-center gap-3">
          <input value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter by file name"
            className="px-2 py-1 text-xs font-mono bg-white/5 border border-white/10 rounded text-gray-200 w-52" />
          <label className="text-xs text-gray-400 font-mono flex items-center gap-1 cursor-pointer">
            <input type="checkbox" checked={showCode} onChange={(e) => setShowCode(e.target.checked)} /> show code
          </label>
        </div>
      </div>
      {!shownHandoffs.length ? <Empty>{handoffs.length ? 'No handoffs match' : 'No handoffs found'}</Empty> : (
        <table className="w-full text-xs font-mono">
          <thead>
            <tr className="text-gray-500 text-left border-b border-white/5">
              <th className="py-1 pr-3">Time</th><th className="pr-3">Writer to reader</th>
              <th className="pr-3">File</th><th className="pr-3">Kind</th>
              <th className="pr-3 text-right">Tokens</th><th>Fresh</th>
            </tr>
          </thead>
          <tbody>
            {shownHandoffs.map((h, i) => (
              <tr key={i} className="border-b border-white/5 text-gray-300">
                <td className="py-1.5 pr-3 whitespace-nowrap">{fmtClock(h.read_time)}</td>
                <td className="pr-3 whitespace-nowrap">{labelOf(h.writer)} <span className="text-gray-600">{'→'}</span> {labelOf(h.reader)}</td>
                <td className="pr-3 max-w-[24rem] truncate" title={h.file}>{relPath(h.file, root)}</td>
                <td className="pr-3 text-gray-500">{h.kind || '?'}</td>
                <td className="pr-3 text-right">{fmtTokens(h.tokens)}</td>
                <td className={h.fresh === true ? 'text-green-400' : h.fresh === false ? 'text-red-400' : 'text-gray-500'}>
                  {h.fresh === true ? 'yes' : h.fresh === false ? 'no' : '?'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>

    <div className="glass-card p-4">
      <h3 className="text-sm font-bold text-white mb-3">Stale reads</h3>
      {!stale.length ? <Empty>None found</Empty> : (
        <ul className="space-y-2 text-xs font-mono">
          {stale.map((s, i) => (
            <li key={i} className="p-2 rounded bg-amber-500/5 border border-amber-500/20 text-gray-300">
              <span className="text-amber-300">{labelOf(s.agent)}</span> read <span title={s.file}>{relPath(s.file, root)}</span> at {fmtClock(s.read_time)};
              {' '}<span className="text-cyan-300">{labelOf(s.changed_by)}</span> changed it at {fmtClock(s.changed_time)};
              {' '}acted at {fmtClock(s.acted_time)}
              <span className="ml-2 text-gray-500">({s.certainty || 'unknown'})</span>
            </li>
          ))}
        </ul>
      )}
    </div>

    <div className="glass-card p-4 overflow-x-auto">
      <h3 className="text-sm font-bold text-white mb-3">Cost per handoff file</h3>
      {!costs.length ? <Empty>None found</Empty> : (
        <table className="w-full text-xs font-mono">
          <thead>
            <tr className="text-gray-500 text-left border-b border-white/5">
              <th className="py-1 pr-3">File</th><th className="pr-3 text-right">Readers</th>
              <th className="pr-3 text-right">Tokens</th><th className="pr-3 text-right">Cost</th><th>Note</th>
            </tr>
          </thead>
          <tbody>
            {costs.map((c, i) => (
              <tr key={i} className="border-b border-white/5 text-gray-300">
                <td className="py-1.5 pr-3 max-w-[24rem] truncate" title={c.file}>{relPath(c.file, root)}</td>
                <td className="pr-3 text-right">{num(c.readers)}</td>
                <td className="pr-3 text-right">{fmtTokens(c.tokens)}</td>
                <td className="pr-3 text-right">{fmtCost(c.cost)}</td>
                <td className="text-gray-500">{c.note || ''}</td>
              </tr>
            ))}
            <tr className="text-white font-bold">
              <td className="py-1.5 pr-3">Total</td><td />
              <td className="pr-3 text-right">{fmtTokens(costs.reduce((s, c) => s + num(c.tokens), 0))}</td>
              <td className="pr-3 text-right">{fmtCost(costs.reduce((s, c) => s + num(c.cost), 0))}</td><td />
            </tr>
          </tbody>
        </table>
      )}
    </div>
    </>}
    </>
  )
}
