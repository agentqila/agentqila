import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useStore } from '../../store'
import TimelineRail from '../TimelineRail'
import { TIMELINE_KIND_STYLE, formatTimestamp } from '../timelineShared'
import { fmtMsFine, latencyTitle } from '../../traceTiming'
import {
  arr, num, fmtUsd, fmtCost, fmtTokens, fmtSaved, fmtWhen, APPROX_REQUEST_NOTE, runTabUrl, cleanTurn, fetchJson, errText,
  timelineKind, fmtRel, barPct, withHandoffs, initialOpenTurns, classicUrl, orderTurns, promptMark,
} from '../../runsShared'
import { fmtContent, CONTENT_NOTE } from '../../tokenKinds'
import { capRows, nextShown, LIST_CAP } from '../../ds/viewCap'
import OrderToggle, { useTimelineOrder } from './OrderToggle'
import { cleanSpan, spanFocus, spanRowId, SPAN_MISSING } from '../../ds/timelineFocus'
import EntityLink from '../ds/EntityLink'
import { scrollBehavior } from '../../ds/motion'

/* One event row: rail (relative time, dot, line) + what happened. Clicks: a request opens the Execution
   Trace tab on it, an agent/subagent its child run, a tool its span page. */
export function EventRow({ ev, runId, turnStart, maxDur, isLast, focused = false }) {
  const vk = timelineKind(ev)
  const st = TIMELINE_KIND_STYLE[vk] || TIMELINE_KIND_STYLE.tool_ok
  const t = Date.parse(ev.time || '')
  const rel = isNaN(t) || isNaN(turnStart) ? '' : fmtRel(t - turnStart)
  const pct = barPct(ev.duration_ms, maxDur)
  const agentChip = ev.agent && ev.agent !== 'main'
    ? <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-orange-500/10 text-orange-300 truncate max-w-[160px]" title={ev.agent}>{ev.agent}</span>
    : null

  let title = null
  let detail = null
  if (ev.kind === 'request') {
    const label = `${(ev.model || 'request').replace('claude-', '')}`
    title = ev.traced
      ? <Link to={runTabUrl(runId, 'trace', { request: ev.request_id })} className="hover:underline" style={{ color: st.color }}>{label}</Link>
      : <span title="Usage was recorded for this request but no trace" style={{ color: st.color }}>{label} (no trace)</span>
    detail = (
      <>
        <span>{fmtTokens(num(ev.input_tokens) + num(ev.cache_read_tokens) + num(ev.cache_write_tokens))} in · {fmtTokens(ev.output_tokens)} out</span>
        <span>{fmtUsd(ev.cost_usd)}</span>
        {ev.latency_ms !== null && ev.latency_ms !== undefined ? <span title={latencyTitle(ev.latency_source)}>{fmtMsFine(ev.latency_ms)}</span> : null}
        {fmtSaved(ev.compression_tokens_saved) ? <span className="text-emerald-300" title={`compression saved ${num(ev.compression_tokens_saved)} tokens · est. ${fmtUsd(ev.compression_usd_saved)}`}>{fmtSaved(ev.compression_tokens_saved)}</span> : null}
        {ev.miss ? <span className="text-amber-300">cache miss</span> : null}
        {ev.warned ? <span className="text-yellow-300">warned</span> : null}
        {ev.blocked ? <span className="text-red-400">blocked</span> : null}
        {ev.error ? <span className="text-red-400">error</span> : null}
      </>
    )
  } else if (ev.kind === 'handoff') {
    const n = ev.note || {}
    title = <span style={{ color: st.color }}>Handoff</span>
    detail = (
      <>
        <span className="text-amber-200 truncate">{n.text || `read ${n.file || 'a report'}`}</span>
        {n.writer_request_id ? <Link to={runTabUrl(runId, 'trace', { request: n.writer_request_id })} className="underline">writing request</Link> : null}
      </>
    )
  } else if (ev.kind === 'subagent' || (ev.kind === 'agent' && ev.child_run_id)) {
    const child = ev.child_run_id
    const label = ev.kind === 'subagent' ? (ev.title || ev.name || 'subagent') : ev.name
    title = <Link to={runTabUrl(child, 'timeline')} className="hover:underline" style={{ color: st.color }}>{label}</Link>
    detail = (
      <>
        {ev.kind === 'agent' && ev.child_title ? <span className="truncate max-w-[280px]" title={ev.child_title}>{ev.child_title}</span> : null}
        {ev.kind === 'subagent' ? <span>{num(ev.requests)} req</span> : null}
        <span>{fmtUsd(ev.kind === 'subagent' ? ev.cost_usd : ev.child_cost_usd)}</span>
        {ev.kind === 'agent' ? <EntityLink bare kind="span" id={ev.span_id} run={runId} className="underline"><>span</></EntityLink> : null}
      </>
    )
  } else {
    title = ev.span_id
      ? <EntityLink bare kind="span" id={ev.span_id} run={runId} className="hover:underline"><span style={{ color: st.color }}>{ev.name}</span></EntityLink>
      : <span style={{ color: st.color }}>{ev.name}</span>
    detail = (
      <>
        {num(ev.calls) ? <span>{num(ev.calls)} call{num(ev.calls) === 1 ? '' : 's'}</span> : null}
        {num(ev.input_tokens) ? <span title={CONTENT_NOTE}>content {fmtContent(ev.input_tokens, ev.output_tokens)} (AQ)</span> : null}
        {ev.error ? <span className="text-red-400 truncate" title={ev.error}>{ev.error}</span> : null}
      </>
    )
  }

  return (
    <div className={`flex gap-2 group ${focused ? 'ring-1 ring-cyan-400/60 rounded-lg bg-cyan-500/5' : ''}`}
      id={ev.span_id ? spanRowId(String(ev.span_id).toLowerCase()) : undefined}
      aria-current={focused ? 'true' : undefined} data-focused={focused ? 'true' : undefined}>
      <TimelineRail time={rel} title={formatTimestamp(ev.time)} color={st.color} filled={vk === 'tool_error'} isLast={isLast} width="w-20" />
      <div className="flex-1 min-w-0 pb-2">
        <div className="flex items-center gap-2 rounded-lg px-3 py-1.5 -ml-1 border-l-2 text-[11px] font-mono" style={{ borderLeftColor: st.color }}>
          <span aria-hidden="true" style={{ color: st.color }}>{st.icon}</span>
          <span className="text-[10px] uppercase tracking-wider text-gray-500">{st.label}</span>
          <span className="font-bold truncate min-w-0">{title}</span>
          {agentChip}
          {ev.duration_ms !== null && ev.duration_ms !== undefined
            ? <span className="text-gray-500 ml-auto whitespace-nowrap">{num(ev.duration_ms) >= 1000 ? `${(num(ev.duration_ms) / 1000).toFixed(1)}s` : `${Math.round(num(ev.duration_ms))}ms`}</span>
            : (vk === 'tool_open' ? <span className="text-cyan-400 ml-auto animate-pulse">running</span> : null)}
        </div>
        <div className="flex items-center gap-3 px-3 mt-0.5 text-[10px] font-mono text-gray-500 flex-wrap">
          {detail}
          {ev.placed === 'time' ? <span className="text-gray-600" title="Recorded before spans carried their turn: placed by time">placed by time</span> : null}
        </div>
        {pct > 0 ? (
          <div className="px-3 mt-1">
            <div className="h-1 bg-white/5 rounded-full overflow-hidden max-w-[300px]">
              <div className="h-full rounded-full" style={{ width: `${pct}%`, background: st.color }} />
            </div>
          </div>
        ) : null}
      </div>
    </div>
  )
}

function TurnSection({ turn, runId, notes, open, onToggle, onSelect, highlighted, sectionRef, focusSpan = '' }) {
  const events = useMemo(() => withHandoffs(turn.events, notes), [turn.events, notes])
  const start = Date.parse(turn.started_at || '')
  const maxDur = Math.max(0, ...arr(turn.events).map((e) => num(e.duration_ms)))
  const counts = arr(turn.events).reduce((m, e) => { m[e.kind] = (m[e.kind] || 0) + 1; return m }, {})
  const label = turn.turn_seq ? `Turn ${turn.turn_seq}` : 'Before the first turn / unknown'
  return (
    <div ref={sectionRef} className={`glass-card p-3 ${highlighted ? 'border-cyan-400/40' : ''}`}>
      <div className="flex items-center gap-2 flex-wrap">
        <button onClick={onToggle} aria-expanded={open} className="text-xs font-mono text-gray-300 hover:text-white">
          {open ? '▾' : '▸'} <span className="font-bold">{label}</span>
        </button>
        {turn.title ? <span className="text-xs text-white truncate min-w-0 max-w-[60%]" title={turn.title}>{turn.title}</span> : null}
        {promptMark(turn.prompt_kind) ? <span className="text-[10px] font-mono px-1.5 rounded bg-white/5 text-gray-400" title="This turn's prompt was machine-generated">{promptMark(turn.prompt_kind)}</span> : null}
        <span className="text-[10px] font-mono text-gray-500 ml-auto whitespace-nowrap">
          {fmtWhen(turn.started_at)} · {num(turn.requests)} req{num(turn.requests) > num(counts.request) ? ` (${num(counts.request)} listed)` : ''} · {num(counts.tool)} tools · {num(counts.agent) + num(counts.subagent)} agents · {fmtCost(turn.cost_usd, turn.cost_approximate)}
        </span>
        {turn.turn_seq ? <button onClick={onSelect} className="text-[10px] font-mono text-cyan-300 hover:underline">link</button> : null}
        {turn.run_span_id ? <Link to={classicUrl(turn.run_span_id)} className="text-[10px] font-mono text-gray-400 hover:text-cyan-300">classic</Link> : null}
      </div>
      {open ? (
        <div className="mt-2">
          {events.length ? events.map((ev, i) => (
            <EventRow key={(ev.span_id || ev.request_id || ev.child_run_id || '') + ev.kind + i} ev={ev} runId={runId}
              turnStart={start} maxDur={maxDur} isLast={i === events.length - 1}
              focused={!!focusSpan && String(ev.span_id || '').toLowerCase() === focusSpan} />
          )) : <div className="text-[11px] text-gray-500 font-mono">No events.</div>}
        </div>
      ) : null}
    </div>
  )
}

/* Timeline tab: per turn, every tool call, request, subagent and handoff in time order.
   `handoffs` is RunPage's /api/runs/{id}/handoffs payload (fetched once per run, P13). */
export default function RunTimelineTab({ runId, handoffs, handoffsError = null, approxRequests = 0 }) {
  const [params, setParams] = useSearchParams()
  const turnParam = cleanTurn(params.get('turn') || '')
  const spanParam = cleanSpan(params.get('span') || '')
  const spanDone = useRef('')
  const debounced = useStore((s) => s.debouncedEventCount)
  const [order, setOrder] = useTimelineOrder()
  const [state, setState] = useState({ runId: null, data: null, error: null })
  const [shownTurns, setShownTurns] = useState(LIST_CAP)  // long runs: render 100 turns, 'show more' adds 100
  const [open, setOpen] = useState(null)  // Set of expanded turns; null until the first load
  const refs = useRef({})
  const scrolled = useRef('')

  // Refetched on live events; a failed refresh keeps what is shown. Keyed by run id (stale guard).
  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/timeline?order=${order}`)
      .then((d) => { if (!dead) setState({ runId, data: d, error: null }) })
      .catch((e) => { if (!dead) setState((cur) => ({ runId, data: cur.runId === runId ? cur.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, debounced, order])

  const cur = state.runId === runId ? state : { data: null, error: null }
  const data = cur.data
  const turns = useMemo(() => orderTurns(data && data.turns, order), [data, order])
  const notes = useMemo(() => arr(handoffs && handoffs.notes), [handoffs])

  // First load: open the deep-linked turn (or all / the last); later refreshes keep the user's choice.
  useEffect(() => {
    if (data && open === null) setOpen(initialOpenTurns(turns, turnParam))
  }, [data, open, turns, turnParam])

  // A deep-linked turn opens and scrolls into view once per turn value.
  useEffect(() => {
    if (!data || turnParam === '' || scrolled.current === turnParam) return
    const n = Number(turnParam)
    if (!turns.some((t) => t.turn_seq === n)) return
    scrolled.current = turnParam
    setOpen((s) => (s && s.has(n) ? s : new Set([...(s || []), n])))
    const el = refs.current[n]
    if (el && el.scrollIntoView) el.scrollIntoView({ block: 'start', behavior: scrollBehavior() })
  }, [data, turns, turnParam])

  useEffect(() => {
    if (!data || !spanParam || spanDone.current === spanParam) return
    const f = spanFocus(turns, spanParam)
    if (!f.found) return
    spanDone.current = spanParam
    setOpen((s) => (s && s.has(f.turnSeq) ? s : new Set([...(s || []), f.turnSeq])))
    setTimeout(() => {
      const el = typeof document !== 'undefined' && document.getElementById ? document.getElementById(spanRowId(f.span)) : null
      if (el && el.scrollIntoView) el.scrollIntoView({ block: 'center', behavior: 'smooth' })
    }, 0)
  }, [data, turns, spanParam])

  const toggle = (n) => setOpen((s) => {
    const next = new Set(s || [])
    if (next.has(n)) next.delete(n); else next.add(n)
    return next
  })
  const select = (n) => {
    const p = new URLSearchParams(params)
    p.set('tab', 'turns'); p.set('view', 'events')
    p.set('turn', String(n))
    setParams(p)
  }
  const allOpen = open && turns.length && turns.every((t) => open.has(t.turn_seq))

  if (cur.error && !data) return <div className="text-xs text-red-400 font-mono">{cur.error}</div>
  if (!data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading timeline…</div>
  const focus = spanFocus(turns, spanParam)
  return (
    <div className="space-y-3">
      <div className="flex items-center gap-3 text-[11px] font-mono text-gray-500 flex-wrap">
        <span>{turns.length} turn{turns.length === 1 ? '' : 's'} · {num(data.events_total)} events</span>
        <OrderToggle order={order} onChange={setOrder} />
        {turns.length ? <button onClick={() => setOpen(allOpen ? new Set() : new Set(turns.map((t) => t.turn_seq)))} className="text-cyan-300 hover:underline">{allOpen ? 'collapse all' : 'expand all'}</button> : null}
        {Object.entries(TIMELINE_KIND_STYLE).map(([k, s]) => (
          <span key={k} className="inline-flex items-center gap-1"><span style={{ color: s.color }}>{s.icon}</span>{s.label}</span>
        ))}
      </div>
      {cur.error ? <div className="text-xs text-red-400 font-mono">Refresh failed: {cur.error}</div> : null}
      {handoffsError ? <div className="text-[10px] font-mono text-gray-500">Handoff notes unavailable ({handoffsError}).</div> : null}
      {num(approxRequests) > 0 ? <div className="text-[10px] font-mono text-gray-500">{APPROX_REQUEST_NOTE}</div> : null}
      {data.truncated ? <div className="text-[10px] font-mono text-amber-300">Very large run: older events are omitted, the latest are shown ({num(data.events_total)} found).</div> : null}
      {focus.span && !focus.found ? <div className="text-[11px] text-amber-300 font-mono" role="status" data-testid="span-not-in-view">{SPAN_MISSING}. <Link to={runTabUrl(runId, 'overview')} className="text-cyan-300 hover:underline">Open the run</Link></div> : null}
      {!turns.length ? <div className="glass-card p-4 text-xs text-gray-500 font-mono text-center">No tool calls or requests recorded for this run yet.</div> : null}
      {capRows(turns, shownTurns).rows.map((t) => (
        <TurnSection key={t.turn_seq} turn={t} runId={runId} notes={notes} open={!!(open && open.has(t.turn_seq))}
          onToggle={() => toggle(t.turn_seq)} onSelect={() => select(t.turn_seq)}
          highlighted={turnParam !== '' && Number(turnParam) === t.turn_seq}
          sectionRef={(el) => { refs.current[t.turn_seq] = el }} focusSpan={focus.found && focus.turnSeq === t.turn_seq ? focus.span : ''} />
      ))}
      {capRows(turns, shownTurns).hidden > 0 ? (
        <button onClick={() => setShownTurns(nextShown)} className="text-[11px] font-mono text-cyan-300 hover:underline" data-testid="show-more-turns">
          Show more ({capRows(turns, shownTurns).hidden} more turns)
        </button>
      ) : null}
    </div>
  )
}
