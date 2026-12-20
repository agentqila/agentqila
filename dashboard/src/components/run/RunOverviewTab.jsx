import React from 'react'
import EtaChip from '../ds/EtaChip'
import { useEtaLive } from '../ds/useEta'
import { etaByRun } from '../../ds/eta'
import InfoTip from '../ds/InfoTip'
import { Link } from 'react-router-dom'
import OrderToggle, { useTimelineOrder } from './OrderToggle'
import useDebugProbe from './useDebugProbe'
import useRunJson from './useRunJson'
import SignalChips from './SignalChips'
import { LENSES, cleanLens, indexNodes, lensColor, needsAttention, nodeIdOf, SIGNALS_TRUNCATED, SIGNALS_UNAVAILABLE } from '../../ds/runSignals'
import { heldByTurn } from '../../ds/runTurnsView'
import { kpiSubs } from '../../ds/runSummary'
import { arr, num, fmtUsd, fmtDuration, fmtCompressed, fmtCompressedApprox, APPROX_SUFFIX, runTabUrl, childLabel, overviewRowsOrdered, childKind } from '../../runsShared'

const SPLIT = [['cache_read', 'Cache read', '#22d3ee'], ['cache_write', 'Cache write', '#f59e0b'],
  ['input', 'Uncached input', '#a855f7'], ['output', 'Output', '#10b981']]

// Tool health by colour (always with a count, never colour alone): none failed = neutral, some = amber, a fifth or more = red.
const toolsLabel = (tk) => {
  const n = tk.reduce((a, x) => a + x.count, 0), f = tk.reduce((a, x) => a + x.failed, 0)
  return `${n} tool calls${f ? ` · ${f} failed` : ''}`
}
// A small sphere says how the tool did: green none failed, amber up to 20% failed, red above that.
const toolDotClass = (t) => (!t.failed ? 'bg-green-500' : t.failed / t.count <= 0.2 ? 'bg-amber-500' : 'bg-red-600')
const toolHealth = (t) => (!t.failed ? 'none failed' : `${t.failed} returned an error (${Math.round((t.failed / t.count) * 100)}%)`)

// "Nov 23, 14:03 → 14:09" (the date again only when the turn crosses midnight).
const hm = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '')
const dm = (iso) => (iso ? new Date(iso).toLocaleDateString([], { month: 'short', day: 'numeric' }) : '')
const turnWhen = (a, b) => {
  if (!a) return ''
  const end = !b ? '' : dm(a) === dm(b) ? hm(b) : `${dm(b)} ${hm(b)}`
  return `${dm(a)} ${hm(a)}${end && end !== hm(a) ? ` → ${end}` : ''}`
}

function Stat({ label, value, sub, title }) {
  return (
    <div className="glass-card p-4" title={title || undefined}>
      <div className="cc-text-label uppercase tracking-wider text-gray-500 font-mono">{label}</div>
      <div className="text-xl font-bold text-white mt-1 font-mono">{value}</div>
      {sub ? <div className="cc-text-label text-gray-400 mt-1 truncate">{sub}</div> : null}
    </div>
  )
}

export default function RunOverviewTab({ data }) {
  const [order, setOrder] = useTimelineOrder()
  const run = data.run || {}
  const children = arr(data.children)
  const turns = arr(data.turns)
  const split = data.cost_split || {}
  const splitTotal = SPLIT.reduce((s, [k]) => s + num(split[k]), 0)
  const health = data.cache_health || {}
  const k = kpiSubs(run)
  const probe = useDebugProbe(10000)
  // The six signals per node (Rust decides every value and tone); a failed read leaves the chips out with one line saying so.
  const sig = useRunJson(run.run_id || '', `/api/runs/${encodeURIComponent(run.run_id || '')}/signals`)
  const sigNodes = React.useMemo(() => indexNodes(sig.data), [sig.data])
  const sigDefs = (sig.data && sig.data.definitions) || {}
  const [showClean, setShowClean] = React.useState(false)
  const [lens, setLensRaw] = React.useState(() => { try { return cleanLens(window.localStorage.getItem('cc.run.lens')) } catch { return 'none' } })
  const setLens = (v) => { const l = cleanLens(v); setLensRaw(l); try { window.localStorage.setItem('cc.run.lens', l) } catch { /* private window */ } }
  // Sub-agent rows: each live child shows its own estimate (the live list is read only when a child was active in the last hour).
  const anyLive = children.some((c) => Date.now() - (Date.parse(c.ended_at || '') || 0) < 3600e3)
  const etaMap = etaByRun(useEtaLive(anyLive))
  const heldTurns = heldByTurn(probe.paused, new Set([run.run_id, ...children.map((c) => c.run_id)].filter(Boolean)))
  const t0 = Date.parse(run.started_at || '')
  const t1 = Math.max(Date.parse(run.ended_at || '') || t0, ...children.map((c) => Date.parse(c.ended_at || '') || t0))
  const span = Math.max(t1 - t0, 1)
  const bar = (s, e) => {
    const a = Date.parse(s || ''), b = Date.parse(e || '')
    if (isNaN(a) || isNaN(t0)) return null
    const left = Math.max(0, ((a - t0) / span) * 100)
    const width = Math.max((((isNaN(b) ? a : b) - a) / span) * 100, 0.5)
    return { left: `${left}%`, width: `${Math.min(width, 100 - left)}%` }
  }
  // Hierarchy: the agent (this run), its turns, and under each turn the tool calls by kind and the subagents it spawned;
  // a subagent shows its own turn count and the tool kinds it used.
  const [showTools, setShowTools] = React.useState(true)
  const [collapsed, setCollapsed] = React.useState(() => new Set())
  const toggle = (key) => setCollapsed((cur) => { const n = new Set(cur); if (n.has(key)) n.delete(key); else n.add(key); return n })
  const toolsOf = (runId, turn) => {
    const m = new Map()
    for (const t of arr(data.tool_kinds)) {
      if (t.run_id !== runId || (turn !== undefined && num(t.turn) !== turn)) continue
      const cur = m.get(t.name) || { count: 0, failed: 0 }
      m.set(t.name, { count: cur.count + num(t.count), failed: cur.failed + num(t.failed) })
    }
    return [...m.entries()].sort((x, y) => y[1].count - x[1].count).map(([name, v]) => ({ name, ...v }))
  }
  const sealed = (x) => !x || String(x).startsWith('[SEALED')
  const humanStarted = !['script', 'subagent'].includes(String(run.origin || ''))
  const agentName = run.agent_name || (!sealed(run.title) ? run.title : '') || run.client || 'agent'
  const rows = [{ key: 'agent-root', level: 0, tag: 'agent', label: agentName, to: runTabUrl(run.run_id, 'trace', {}), s: run.started_at, e: run.ended_at, color: '#6366f1', sub: `${run.origin && run.origin !== 'unknown' ? `${run.origin} · ` : ''}${num(run.turns)} turns · ${fmtUsd(run.total_cost_usd)}`, by: run.origin ? `Started by ${run.origin}` : '' }]
  // Who called a subagent: the run named by its parent_run_id. Children of this run hang under the turn that started them;
  // a subagent started by another subagent hangs under that subagent, one level deeper.
  const ids = new Set(children.map((c) => c.run_id))
  const byParent = new Map()
  for (const c of children) {
    if (c.parent_run_id && c.parent_run_id !== run.run_id && ids.has(c.parent_run_id)) {
      if (!byParent.has(c.parent_run_id)) byParent.set(c.parent_run_id, [])
      byParent.get(c.parent_run_id).push(c)
    }
  }
  const topLevel = children.filter((c) => !(c.parent_run_id && c.parent_run_id !== run.run_id && ids.has(c.parent_run_id)))
  const t_of = (c) => (c.first_turn === null || c.first_turn === undefined ? '' : ` in turn ${c.first_turn}`)
  const pushChild = (c, level, callerName, where) => {
    rows.push({ key: c.run_id, runId: c.run_id, level, tag: childKind(c) === 'subagent' ? 'subagent' : 'side call', by: `Called by ${callerName}${where}`, label: childLabel(c), to: `/runs/${c.run_id}`, s: c.started_at, e: c.ended_at, color: c.tool_use_id ? '#06b6d4' : '#a78bfa', sub: `${num(c.turns)} turns · ${fmtUsd(c.cost_usd)}`, eta: etaMap[c.run_id] })
    const ck = showTools ? toolsOf(c.run_id) : []
    if (ck.length) rows.push({ key: `tools-${c.run_id}`, level: level + 1, tag: 'tools', to: `/runs/${c.run_id}`, label: toolsLabel(ck), tools: ck })
    for (const k of byParent.get(c.run_id) || []) pushChild(k, level + 1, childLabel(c), t_of(k))
  }
  for (const r of overviewRowsOrdered(turns, topLevel, order)) {
    if (r.kind === 'turn') {
      const t = r.turn
      rows.push({ key: `t${t.turn_seq}`, turn: num(t.turn_seq), level: 1, tag: 'turn', hi: humanStarted, label: num(t.turn_seq) ? `Turn ${t.turn_seq}` : 'Before the first turn', to: runTabUrl(run.run_id, 'trace', { turn: t.turn_seq }), s: t.started_at, e: t.ended_at, color: '#6366f1', sub: `${t.requests} req · ${fmtUsd(t.cost_usd)}`, when: turnWhen(t.started_at, t.ended_at), held: heldTurns.get(num(t.turn_seq)) || 0 })
      for (const h of arr(data.human_asks).filter((x) => x.run_id === run.run_id && num(x.turn) === num(t.turn_seq))) {
        rows.push({ key: `ha-${h.run_id}-${h.turn}-${h.at}`, level: 2, tag: 'ha', to: runTabUrl(run.run_id, 'trace', { turn: t.turn_seq }), label: h.name === 'ExitPlanMode' ? 'Plan approval asked' : 'Question asked', s: h.at, e: h.at, color: '#f43f5e', sub: [h.failed ? 'errored' : '', num(h.wait_s) >= 1 ? `waited ${fmtDuration(h.wait_s)}` : ''].filter(Boolean).join(' · ') })
      }
      const tk = showTools ? toolsOf(run.run_id, num(t.turn_seq)) : []
      if (tk.length) rows.push({ key: `tools-${t.turn_seq}`, level: 2, tag: 'tools', to: runTabUrl(run.run_id, 'trace', { turn: t.turn_seq }), label: toolsLabel(tk), tools: tk })
      continue
    }
    pushChild(r.child, 2, agentName, t_of(r.child))
  }

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Stat label="Total cost" value={fmtUsd(run.total_cost_usd)} sub={k.cost.sub} title={k.cost.title} />
        <Stat label="Requests" value={num(run.requests)} sub={k.requests.sub} title={k.requests.title} />
        <Stat label="Turns" value={num(run.turns)} sub={k.turns.sub} />
        <Stat label="Duration" value={fmtDuration(run.duration_s)} sub={k.duration.sub} />
        <Stat label="Cache misses" value={num(run.cache_misses)} sub={k.misses.sub} title={k.misses.title} />
        <Stat label="Warnings" value={num(run.warned) + num(run.blocked)} sub={k.warnings.sub} />
        <Stat label="Compression" value={`${fmtCompressedApprox(run.total_compression_tokens_saved, run.total_compression_approx_requests)} tok`}
          sub={`est. ${fmtUsd(run.total_compression_usd_saved)} saved`}
          title={`est. ${fmtUsd(run.total_compression_usd_saved)} saved incl. subagents${num(run.total_compression_tokens_added) ? ` · +${fmtCompressed(run.total_compression_tokens_added)} grew` : ''}${num(run.total_compression_approx_requests) ? ` ${APPROX_SUFFIX}` : ''}`} />
      </div>
      {data.truncated ? <div className="cc-text-label text-amber-300 font-mono">Very large run: the cost split and turn timeline use the first 20,000 calls only.</div> : null}
      <div className="glass-card p-4">
        <h3 className="text-sm font-bold text-white mb-3">Cost split</h3>
        {splitTotal > 0 ? (
          <>
            <div className="flex h-4 rounded overflow-hidden bg-white/5">
              {SPLIT.map(([k, label, color]) => (
                <div key={k} title={`${label}: ${fmtUsd(split[k])}`} style={{ width: `${(num(split[k]) / splitTotal) * 100}%`, background: color }} />
              ))}
            </div>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 mt-3 text-xs font-mono">
              {SPLIT.map(([k, label, color]) => (
                <div key={k}>
                  <div className="flex items-center gap-1.5 text-gray-400"><span className="inline-block w-2 h-2 rounded-sm" style={{ background: color }} />{label}</div>
                  <div className="text-white">{fmtUsd(split[k])} <span className="text-gray-500">({((num(split[k]) / splitTotal) * 100).toFixed(0)}%)</span></div>
                </div>
              ))}
            </div>
          </>
        ) : <div className="text-xs text-gray-500 font-mono">No LLM usage recorded for this run.</div>}
      </div>
      <div className="glass-card p-4">
        <div className="flex items-center justify-between gap-2 mb-3">
          <h3 className="text-sm font-bold text-white">Timeline of turns and subagents</h3>
          <div className="flex items-center gap-3">
            {sigNodes.size ? (
              <label className="flex items-center gap-1.5 cc-text-label text-gray-400">Lens
                <select value={lens} onChange={(e) => setLens(e.target.value)} data-testid="signal-lens" aria-label="Colour the bars by a signal" className="bg-transparent border border-gray-400/40 rounded px-1 text-gray-300">
                  {LENSES.map(([id, label]) => <option key={id} value={id} className="text-black">{label}</option>)}
                </select>
              </label>
            ) : null}
            {lens !== 'none' && sigNodes.size ? (
              <label className="flex items-center gap-1.5 cc-text-label text-gray-400 cursor-pointer" title="The lens keeps only the turns it judged watch or bad">
                <input type="checkbox" checked={showClean} onChange={(e) => setShowClean(e.target.checked)} data-testid="lens-show-clean" />Show clean turns
              </label>
            ) : null}
            <label className="flex items-center gap-1.5 cc-text-label text-gray-400 cursor-pointer"><input type="checkbox" checked={showTools} onChange={(e) => setShowTools(e.target.checked)} />Tool calls</label>
            <button type="button" className="cc-text-label text-gray-400 hover:text-white" onClick={() => setCollapsed(collapsed.size ? new Set() : new Set(rows.filter((r, i) => rows[i + 1] && rows[i + 1].level > r.level && r.level >= 1).map((r) => r.key)))} data-testid="timeline-collapse-all">{collapsed.size ? 'Expand all' : 'Collapse turns'}</button>
            <OrderToggle order={order} onChange={setOrder} />
          </div>
        </div>
        {sig.error && !sigNodes.size ? <div className="cc-text-label text-gray-500 font-mono mb-2" data-testid="signals-unavailable">{SIGNALS_UNAVAILABLE}</div> : null}
        {sig.data && sig.data.truncated ? <div className="cc-text-label text-amber-300 font-mono mb-2">{SIGNALS_TRUNCATED}</div> : null}
        {!rows.length ? <div className="text-xs text-gray-500 font-mono">No turns recorded.</div> : (
          <div className="space-y-1">
            {(() => {
              // File-tree view: a row is hidden when an ancestor (the nearest row above it at a lower level) is collapsed.
              const stack = []
              // A lens is a filter: only the turns (with their tool rows and subagents) that the lens signal judged watch or bad stay,
              // plus the agent row; "Show clean turns" brings the rest back.
              let shown = rows
              let kept = 0, total = 0
              if (lens !== 'none' && !showClean && sigNodes.size) {
                const blocks = []
                for (const r of rows) {
                  if (r.level <= 1) blocks.push([r])
                  else if (blocks.length) blocks[blocks.length - 1].push(r)
                }
                shown = []
                for (const b of blocks) {
                  if (b[0].level === 0) { shown.push(...b); continue }
                  total += 1
                  if (b.some((r) => needsAttention(sigNodes.get(nodeIdOf(r)), lens))) { kept += 1; shown.push(...b) }
                }
              }
              const visible = shown.map((r, i) => {
                stack.length = r.level
                const hidden = stack.some((k) => k && collapsed.has(k))
                const next = shown[i + 1]
                stack[r.level] = r.key
                return { r, hidden, hasKids: !!next && next.level > r.level }
              })
              const countLine = lens !== 'none' && !showClean && sigNodes.size ? (
                <div key="lens-count" className="cc-text-label text-gray-500 font-mono" data-testid="lens-count">
                  {total ? `${kept} of ${total} turns need a look under ${(LENSES.find((l) => l[0] === lens) || [])[1] || lens}.` : 'No turns to judge under this lens.'}{kept === 0 && total ? ' Nothing here: the lens judged every turn good or had no data.' : ''}
                </div>
              ) : null
              return [countLine, ...visible.filter((v) => !v.hidden).map(({ r, hasKids }) => {
                const style = r.tools ? null : bar(r.s, r.e)
                const code = { agent: 'A', turn: r.hi ? 'HI' : '', ha: 'HA', subagent: 'SA', 'side call': 'SC', tools: 'T' }[r.tag]
                const tagCls = { agent: 'bg-indigo-600 !text-white', turn: 'bg-teal-600 !text-white', subagent: 'bg-cyan-600 !text-white', 'side call': 'bg-purple-600 !text-white', tools: 'bg-amber-600 !text-white', ha: 'bg-rose-600 !text-white' }[r.tag]
                const open = !collapsed.has(r.key)
                const sigNode = sigNodes.get(nodeIdOf(r)) || null
                const full = { agent: 'Agent', turn: 'Human input: a prompt started this turn', subagent: 'Subagent', 'side call': 'Side call', tools: 'Tool calls', ha: 'Human action: the agent asked, a person answered' }[r.tag]
                return (
                  <React.Fragment key={r.key}>
                  <div className="flex items-center gap-2 cc-text-label font-mono">
                    <div className="shrink-0 w-72 flex items-center gap-1 min-w-0" style={{ paddingLeft: `${r.level * 16}px` }}>
                      {hasKids ? (
                        <button type="button" onClick={() => toggle(r.key)} aria-expanded={open} aria-label={`${open ? 'Collapse' : 'Expand'} ${r.label}`} className="shrink-0 w-4 text-gray-400 hover:text-white" data-testid="timeline-toggle">{open ? '▾' : '▸'}</button>
                      ) : <span className="shrink-0 w-4" />}
                      {!code ? <span className="shrink-0 min-w-[1.5rem]" /> : r.to ? (
                        <Link to={r.to} title={`${full}: ${r.label}${r.by ? ` (${r.by})` : ''}`} className={`shrink-0 min-w-[1.5rem] text-center px-1 rounded cc-text-label font-bold ${tagCls}`} data-testid="timeline-tag">{code}</Link>
                      ) : <span className={`shrink-0 min-w-[1.5rem] text-center px-1 rounded cc-text-label font-bold ${tagCls}`} data-testid="timeline-tag" title={`${full}: ${r.label}`}>{code}</span>}
                      {r.to ? (
                        <Link to={r.to} className={`truncate hover:text-cyan-300 ${r.tag === 'agent' ? 'text-white font-bold' : r.tag === 'turn' ? 'text-gray-100' : 'text-gray-400'}`} title={r.label}>{r.label}{r.held ? <span className="ml-1 text-amber-300 font-bold" data-testid="turn-held" title="A request of this turn is held by debug mode now">H held</span> : null}</Link>
                      ) : <span className="truncate text-gray-500" title={r.label}>{r.label}</span>}
                      {r.when ? <span className="shrink-0 cc-text-label text-gray-500" title="Start → end of this turn">{r.when}</span> : null}
                    </div>
                    {sigNode ? <SignalChips node={sigNode} definitions={sigDefs} runId={r.tag === 'agent' || r.tag === 'turn' ? run.run_id : r.runId} kind={r.tag === 'agent' ? 'agent' : r.tag === 'turn' ? 'turn' : 'run'} turn={r.turn} /> : null}
                    {r.tools ? (
                      <div className="flex-1 flex flex-wrap gap-1 min-w-0">
                        {r.tools.map((t) => <Link key={t.name} to={r.to} className="inline-flex items-center gap-1 px-1.5 rounded border bg-amber-500/10 text-gray-800 border-gray-400/40 hover:bg-amber-500/20" title={`${t.name}: ${t.count} call${t.count === 1 ? '' : 's'}, ${toolHealth(t)}. Click to open.`}><span className={`inline-block w-2 h-2 rounded-full ${toolDotClass(t)}`} aria-hidden="true" />{t.name} ×{t.count}{t.failed ? ` ✕${t.failed}` : ''}</Link>)}
                      </div>
                    ) : (
                      <div className="relative flex-1 h-4 bg-white/5 rounded">
                        {style ? <div className="absolute top-0 h-4 rounded" style={{ ...style, background: lensColor(sigNode, lens) || r.color, opacity: 0.8 }} title={sigNode && lens !== 'none' ? `Coloured by ${lens}` : undefined} /> : null}
                      </div>
                    )}
                    <div className="w-32 shrink-0 text-right text-gray-500">{r.sub}</div>
                  </div>
                  {r.eta ? <div className="ml-10 pl-2"><EtaChip est={r.eta} /></div> : null}
                  </React.Fragment>
                )
              })]
            })()}
          </div>
        )}
      </div>
      <div className="glass-card p-4">
        <h3 className="text-sm font-bold text-white mb-2">Cache health</h3>
        <div className={`text-xs font-mono ${health.status === 'warning' ? 'text-amber-300' : 'text-emerald-300'}`}>
          {health.status === 'warning' ? 'Unexpected cache misses' : 'Cache behaving as expected'} · {num(health.misses)} miss(es) · {fmtUsd(health.miss_cost)}
          {health.top_cause ? ` · most common: ${health.top_cause}` : ''}
        </div>
        <ul className="mt-2 space-y-1 text-xs text-gray-300 list-disc pl-5">
          {arr(health.recommendations).map((r) => <li key={r.cause}>{r.advice} <span className="text-gray-500">({r.misses} × {r.cause}, {fmtUsd(r.cost)})</span></li>)}
        </ul>
        <div className="cc-text-label text-gray-600 font-mono mt-2">Own calls only <InfoTip label="Scope of the cache figures">For this agent's own calls; subagents have their own caches (see their run pages).</InfoTip></div>
      </div>
    </div>
  )
}
