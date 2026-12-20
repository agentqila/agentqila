import React, { useEffect, useMemo, useRef, useState } from 'react'
import { pollWhileVisible } from '../../ds/polling'
import { useNavigate } from 'react-router-dom'
import { useStore } from '../../store'
import {
  num, fmtUsd, fmtTokens, fmtDuration, fetchJson, errText, fmtToolErrors, agentDotStyle, agentMapTree,
  AGENT_DOTS, AGENT_SORTS, AGENT_FILTERS, AGENT_MAP_PAGE,
} from '../../runsShared'
import { totalInput, fmtKindsLine } from '../../tokenKinds'

/* Agent map (GET /api/runs/{id}/agents): the main agent on the left, subagents branching right, nested
   subagents as sub-branches. Status hues are the dataviz status palette and never carry meaning alone: every
   dot has an icon and a label. Text stays in text inks; a hairline connector draws the tree. */
const INK = { primary: '#e8e7df', secondary: '#c3c2b7', muted: '#898781', line: 'rgba(255,255,255,0.14)' }
const STUB = 22 // px from a card's top to its connector

function Dot({ dot, running }) {
  const st = agentDotStyle(dot)
  return (
    <span className="inline-flex items-center justify-center w-4 h-4 rounded-full text-[9px] font-bold shrink-0 relative"
      style={{ background: st.color, color: '#1a1a19' }} aria-hidden="true">
      {running ? <span className="absolute inset-0 rounded-full motion-safe:animate-ping" style={{ background: st.color, opacity: 0.35 }} /> : null}
      <span className="relative">{st.icon}</span>
    </span>
  )
}

/* One figure: value in primary ink, its unit/label in muted ink (warn: amber value, an icon-free cue that the
   card's label and tooltip also state). */
function Fig({ value, label, warn = false }) {
  return (
    <span className="whitespace-nowrap">
      <span style={{ color: warn ? '#fab219' : INK.primary }}>{value}</span>
      <span style={{ color: INK.muted }}> {label}</span>
    </span>
  )
}

function AgentCard({ a, onOpen, dim, figures }) {
  const st = agentDotStyle(a.dot)
  const kind = a.kind === 'main' ? 'main agent' : a.kind === 'side' ? 'side call' : (a.agent_type || 'subagent')
  const errs = fmtToolErrors(a.tool_errors, a.tracked_tool_calls, a.tool_calls)
  const summary = `${a.name || 'agent'}, ${st.label}, ${fmtDuration(a.duration_s)}, ${fmtTokens(totalInput(a))} input tokens incl. cache, ` +
    `${fmtTokens(a.output_tokens)} output tokens, ` +
    `${fmtUsd(a.cost_usd)}, ${figures && figures[a.run_id] ? `own ${figures[a.run_id]}, ` : ''}${num(a.tool_calls)} tool calls, tool errors ${errs}, ${num(a.cache_misses)} cache misses`
  const tip = [a.name, a.named && a.title && a.title !== a.name ? `prompt: ${a.title}` : '', `status: ${st.label} — ${st.title}`,
    `LLM tokens: ${fmtKindsLine(a)}`,
    a.running && a.status === 'failed' ? 'also failed: blocked, its last tool call or its Task call failed (shown as running while it is active)' : '',
    a.error_data === 'not_recorded' ? 'tool errors: not recorded for these calls' : '',
    num(a.retries) ? `${num(a.retries)} retries` : '', num(a.cc_errors) ? `${num(a.cc_errors)} proxy-internal errors (not failures)` : '']
    .filter(Boolean).join('\n')
  // The main agent is this page's run: a focusable group, not a button that does nothing.
  const clickable = a.kind !== 'main'
  const Tag = clickable ? 'button' : 'div'
  const tagProps = clickable ? { type: 'button', onClick: () => onOpen(a.run_id) } : { role: 'group', tabIndex: 0 }
  return (
    <Tag {...tagProps} aria-label={summary} title={tip}
      className={`text-left w-64 shrink-0 rounded-lg px-3 py-2 font-mono border transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${clickable ? 'hover:bg-white/[0.06] cursor-pointer' : 'cursor-default'}`}
      style={{ background: 'rgba(255,255,255,0.03)', borderColor: a.running ? 'rgba(12,163,12,0.55)' : 'rgba(255,255,255,0.08)', opacity: dim ? 0.55 : 1 }}>
      <div className="flex items-center gap-2 min-w-0">
        <Dot dot={a.dot} running={a.running} />
        <span className="text-xs font-bold truncate" style={{ color: INK.primary }}>{a.name || String(a.run_id).slice(0, 8)}</span>
      </div>
      <div className="flex items-center gap-2 mt-0.5 text-[10px] min-w-0" style={{ color: INK.secondary }}>
        <span className="truncate">{kind}</span>
        <span className="ml-auto whitespace-nowrap">{st.label}</span>
      </div>
      <div className="flex gap-x-2 mt-1 text-[11px] flex-wrap">
        <Fig value={fmtDuration(a.duration_s)} label="" />
        <Fig value={fmtTokens(totalInput(a))} label="in" />
        <Fig value={fmtTokens(a.output_tokens)} label="out" />
        <Fig value={fmtUsd(a.cost_usd)} label="" />
      </div>
      {figures && figures[a.run_id] ? (
        <div className="text-[10px] mt-0.5" style={{ color: INK.secondary }} title="own model calls' cost · own time (model / tools / idle)">own {figures[a.run_id]}</div>
      ) : null}
      <div className="flex gap-x-2 text-[11px] flex-wrap">
        <Fig value={num(a.tool_calls)} label="tools" />
        <Fig value={errs} label={errs === 'not recorded' ? 'errors' : 'err'} warn={num(a.tool_errors) > 0} />
        <Fig value={num(a.cache_misses)} label="miss" warn={num(a.cache_misses) > 0} />
      </div>
    </Tag>
  )
}

/* One branch: connector (vertical trunk + horizontal stub), the card, and its sub-branches to the right. */
function Branch({ node, last, onOpen, figures }) {
  return (
    <div className="relative pl-6 pb-2">
      <span className="absolute left-0 top-0 border-l" style={{ borderColor: INK.line, height: last ? STUB : '100%' }} aria-hidden="true" />
      <span className="absolute left-0 w-6 border-t" style={{ borderColor: INK.line, top: STUB }} aria-hidden="true" />
      <div className="flex items-start">
        <AgentCard a={node.agent} onOpen={onOpen} dim={!node.match} figures={figures} />
        {node.children.length ? (
          <div className="relative pl-6" role="group" aria-label={`subagents of ${node.agent.name}`}>
            <span className="absolute left-0 w-6 border-t" style={{ borderColor: INK.line, top: STUB }} aria-hidden="true" />
            {node.children.map((c, i) => <Branch key={c.agent.run_id} node={c} last={i === node.children.length - 1} onOpen={onOpen} figures={figures} />)}
          </div>
        ) : null}
      </div>
    </div>
  )
}

function Legend({ counts, filter, setFilter }) {
  return (
    <div className="flex items-center gap-2 flex-wrap text-[11px] font-mono">
      {AGENT_DOTS.map((k) => {
        const st = agentDotStyle(k)
        const inner = (
          <>
            <Dot dot={k} running={false} />
            <span>{st.label}</span>
            <span style={{ color: INK.primary }}>{num(counts && counts[k])}</span>
          </>
        )
        if (k === 'done') {
          return <span key={k} title={st.title} className="flex items-center gap-1.5 px-2 py-0.5 whitespace-nowrap" style={{ color: INK.secondary }}>{inner}</span>
        }
        const active = filter === k
        return (
          <button key={k} type="button" title={`${st.title} · click to show only these`} onClick={() => setFilter(active ? 'all' : k)}
            aria-pressed={active}
            className={`flex items-center gap-1.5 px-2 py-0.5 whitespace-nowrap rounded border focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${active ? 'border-cyan-400/60 bg-white/5' : 'border-white/10 hover:bg-white/5'}`}
            style={{ color: INK.secondary }}>
            {inner}
          </button>
        )
      })}
    </div>
  )
}

export default function AgentMap({ runId, figures }) {
  const navigate = useNavigate()
  const debounced = useStore((s) => s.debouncedEventCount)
  const [state, setState] = useState({ runId: null, data: null, error: null })
  const [sort, setSort] = useState('cost')  // rank agents by what they cost, not by a token count
  const [filter, setFilter] = useState('all')
  const [query, setQuery] = useState('')
  const [limit, setLimit] = useState(AGENT_MAP_PAGE)

  const [again, setAgain] = useState(0)
  const busy = useRef(false)
  const pending = useRef(false)
  const live = useRef(true)
  useEffect(() => () => { live.current = false }, [])

  // Live: refetched on the debounced live-event count, one follow-up fetch when events arrive mid-flight; a
  // failed refresh keeps what is shown. Same pattern as the Health tab.
  useEffect(() => {
    if (busy.current) { pending.current = true; return }
    busy.current = true
    fetchJson(`/api/runs/${runId}/agents`)
      .then((d) => { if (live.current) setState({ runId, data: d, error: null }) })
      .catch((e) => { if (live.current) setState((cur) => ({ runId, data: cur.runId === runId ? cur.data : null, error: errText(e) })) })
      .finally(() => {
        busy.current = false
        if (pending.current && live.current) { pending.current = false; setAgain((n) => n + 1) }
      })
  }, [runId, debounced, again])

  const cur = state.runId === runId ? state : { data: null, error: null }
  const data = cur.data

  // A running dot must turn grey without a new live event: while anything runs, refetch every half window.
  const runningNow = num(data && data.counts && data.counts.running)
  const windowS = num(data && data.running_window_s) || 120
  useEffect(() => {
    if (!runningNow) return undefined
    return pollWhileVisible(() => { if (live.current) setAgain((n) => n + 1) }, Math.max(5, windowS) * 500, { immediate: false })  // paused while hidden
  }, [state, runningNow, windowS])
  const tree = useMemo(() => agentMapTree(data && data.agents, { sort, filter, query, limit }), [data, sort, filter, query, limit])
  if (cur.error && !data) return <div className="text-xs text-red-400 font-mono">{cur.error}</div>
  if (!data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading agent map…</div>
  if (!tree.root) return <div className="text-xs text-gray-500 font-mono">No agents recorded.</div>
  const counts = data.counts || {}
  const open = (id) => navigate(`/runs/${encodeURIComponent(id)}`)
  const sel = 'bg-transparent border border-white/10 rounded px-1.5 py-0.5 text-[11px] font-mono text-gray-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400'
  return (
    <div className="glass-card p-4 space-y-3">
      <div className="flex items-center gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white">Agent map</h3>
        <span className="text-[11px] font-mono" style={{ color: INK.muted }}>
          {num(tree.total)} child run{num(tree.total) === 1 ? '' : 's'}
          {num(counts.running) ? <span style={{ color: INK.secondary }}> · live, updates automatically</span> : null}
        </span>
        <div className="ml-auto flex items-center gap-2 flex-wrap text-[11px] font-mono" style={{ color: INK.secondary }}>
          <label className="flex items-center gap-1">sort
            <select value={sort} onChange={(e) => setSort(e.target.value)} className={sel}>
              {AGENT_SORTS.map((s) => <option key={s.id} value={s.id} className="bg-gray-900">{s.label}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1">show
            <select value={filter} onChange={(e) => { setFilter(e.target.value); setLimit(AGENT_MAP_PAGE) }} className={sel}>
              {AGENT_FILTERS.map((f) => <option key={f.id} value={f.id} className="bg-gray-900">{f.label}</option>)}
            </select>
          </label>
          <input type="search" value={query} placeholder="find agent" aria-label="find agent by name"
            onChange={(e) => { setQuery(e.target.value); setLimit(AGENT_MAP_PAGE) }} className={`${sel} w-32`} />
        </div>
      </div>
      <Legend counts={counts} filter={filter} setFilter={(f) => { setFilter(f); setLimit(AGENT_MAP_PAGE) }} />
      {cur.error ? <div className="text-xs text-red-400 font-mono">Refresh failed: {cur.error}</div> : null}
      {data.truncated ? <div className="text-[10px] font-mono text-amber-300">Very large run: some Task calls were not read, so some subagents may hang under the main agent.</div> : null}
      <div className="overflow-x-auto pb-1">
        <div className="flex items-start min-w-max">
          <AgentCard a={tree.root} onOpen={open} figures={figures} />
          {tree.branches.length ? (
            <div className="relative pl-6" role="group" aria-label="subagents of the main agent">
              <span className="absolute left-0 w-6 border-t" style={{ borderColor: INK.line, top: STUB }} aria-hidden="true" />
              {tree.branches.map((n, i) => (
                <Branch key={n.agent.run_id} node={n} last={i === tree.branches.length - 1 && !tree.hidden} onOpen={open} figures={figures} />
              ))}
            </div>
          ) : (
            <div className="pl-6 pt-4 text-[11px] font-mono" style={{ color: INK.muted }}>
              {num(tree.total) ? 'No agent matches this filter.' : 'No subagents in this run.'}
            </div>
          )}
        </div>
      </div>
      {tree.hidden ? (
        <div className="flex items-center gap-3 text-[11px] font-mono pl-[17.5rem]">
          <button type="button" onClick={() => setLimit((l) => l + AGENT_MAP_PAGE)} className="text-cyan-300 hover:underline">
            show {Math.min(AGENT_MAP_PAGE, tree.hidden)} more
          </button>
          <button type="button" onClick={() => setLimit(100000)} className="text-cyan-300 hover:underline">show all ({tree.hidden} hidden)</button>
        </div>
      ) : null}
      <div className="text-[10px] font-mono" style={{ color: INK.muted }}>
        Names are the Task descriptions (older runs: the prompt's start). Click an agent to open its run.
        {' '}Errors “not recorded”: the proxy did not see these calls' error status.
      </div>
    </div>
  )
}

