import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import useTableFilter from '../ds/TableFilter'
import EntityLink from '../ds/EntityLink'
import InfoTip from '../ds/InfoTip'
import {
  arr, num, fmtUsd, fmtDuration, fmtWhen, runTabUrl, fetchJson, errText, HEALTH_COLORS, fmtMs, pctOf,
  toolLatencyRows, fmtErrorRate, failureNotice, fmtReasons, agentStatusStyle, turnHealthBars, fmtToolErrors,
  turnLabel, turnTick, wrongTurnsNote, turnsNewestFirst, agentsNewestFirst,
} from '../../runsShared'

/* Charts follow the dataviz method: one series hue (blue) for magnitude, the critical status hue only where
   it means "went wrong" (always with an icon and a label), thin marks with 4px rounded data ends, hairline
   recessive axes, a per-mark tooltip (hover and keyboard focus), and a table view of every chart. */
const C = HEALTH_COLORS
const INK = { secondary: '#c3c2b7', muted: '#898781', grid: '#2c2c2a' }

/* One floating tooltip for the tab. Text only (React escapes it). Values lead, labels follow. */
function Tooltip({ tip }) {
  if (!tip) return null
  const left = Math.min(tip.x + 14, (typeof window !== 'undefined' ? window.innerWidth : 1200) - 280)
  return (
    <div role="tooltip" className="fixed z-50 pointer-events-none rounded-md px-2.5 py-1.5 text-[11px] font-mono shadow-lg"
      style={{ left, top: tip.y + 14, background: '#1a1a19', border: '1px solid rgba(255,255,255,0.10)', maxWidth: 270 }}>
      {tip.lines.map(([value, label], i) => (
        <div key={i} className="flex gap-2 items-baseline">
          <span className="text-white font-bold whitespace-nowrap">{value}</span>
          <span style={{ color: INK.secondary }}>{label}</span>
        </div>
      ))}
    </div>
  )
}

/* Pointer + focus handlers that show `lines` for one mark. */
function tipProps(setTip, lines) {
  const at = (e) => setTip({ x: e.clientX, y: e.clientY, lines })
  return {
    onPointerMove: at,
    onPointerLeave: () => setTip(null),
    onFocus: (e) => {
      const r = e.currentTarget.getBoundingClientRect()
      setTip({ x: r.left + r.width / 2, y: r.top + r.height / 2, lines })
    },
    onBlur: () => setTip(null),
  }
}

function Section({ title, subtitle, children, right = null }) {
  return (
    <div className="glass-card p-4">
      <div className="flex items-baseline gap-3 mb-3 flex-wrap">
        <h2 className="text-sm font-bold text-white">{title}</h2>
        {subtitle ? <span className="text-[11px] font-mono" style={{ color: INK.muted }}>{subtitle}</span> : null}
        {right ? <span className="ml-auto">{right}</span> : null}
      </div>
      {children}
    </div>
  )
}

function Swatch({ color, opacity = 1, kind = 'rect' }) {
  return kind === 'tick'
    ? <span aria-hidden="true" className="inline-block w-[2px] h-3 align-middle" style={{ background: color }} />
    : <span aria-hidden="true" className="inline-block w-3 h-2.5 rounded-sm align-middle" style={{ background: color, opacity }} />
}

const th = 'text-left font-normal py-1.5 pr-3 whitespace-nowrap'
const td = 'py-1.5 pr-3 whitespace-nowrap tabular-nums'

/* Slowest calls of one tool: span page and its turn on the Timeline. */
function SlowestCalls({ tool, runId }) {
  const calls = arr(tool.slowest)
  if (!calls.length) return <div className="text-[11px] font-mono" style={{ color: INK.muted }}>No finished calls.</div>
  return (
    <div className="overflow-x-auto"><table className="w-full text-[11px] font-mono mt-1">
      <thead style={{ color: INK.muted }}><tr><th className={th}>Duration</th><th className={th}>Started</th><th className={th}>Turn</th><th className={th}>Span</th></tr></thead>
      <tbody>
        {calls.map((c) => (
          <tr key={c.span_id} className="border-t border-white/5" style={{ color: INK.secondary }}>
            <td className={`${td} text-white`}>{fmtMs(c.duration_ms)}</td>
            <td className={td}>{fmtWhen(c.started_at)}</td>
            <td className={td}>
              {c.turn_seq ? <Link to={runTabUrl(runId, 'timeline', { turn: c.turn_seq })} className="text-cyan-300 hover:underline">Turn {c.turn_seq}</Link> : 'unknown'}
            </td>
            <td className={td}><EntityLink bare kind="span" id={c.span_id} run={runId} className="text-cyan-300 hover:underline"><>open span</></EntityLink></td>
          </tr>
        ))}
      </tbody>
    </table></div>
  )
}

/* Horizontal bars per tool: p50 solid, p50→p95 a lighter extension of the same hue, a max tick. */
function ToolLatency({ tools, runId, setTip, asTable }) {
  const rows = useMemo(() => toolLatencyRows(tools), [tools])
  const [open, setOpen] = useState(null)
  const f = useTableFilter(rows, ['name'], { noun: 'tool' })
  if (!rows.length) return <div className="text-xs font-mono" style={{ color: INK.muted }}>No tool calls recorded for this run.</div>
  const max = Math.max(...rows.map((r) => num(r.p95_ms)))
  if (asTable) {
    return (
      <div className="overflow-x-auto">{f.bar ? <div className="mb-2">{f.bar}</div> : null}<table className="w-full text-[11px] font-mono">
        <thead style={{ color: INK.muted }}><tr><th className={th}>Tool</th><th className={th}>Calls</th><th className={th}>p50</th><th className={th}>p95</th><th className={th}>Max</th></tr></thead>
        <tbody>{f.shown.map((r) => (
          <tr key={r.name} className="border-t border-white/5" style={{ color: INK.secondary }}>
            <td className={`${td} text-white`}>{r.name}</td><td className={td}>{num(r.calls)}</td>
            <td className={td}>{fmtMs(r.p50_ms)}</td><td className={td}>{fmtMs(r.p95_ms)}</td><td className={td}>{fmtMs(r.max_ms)}</td>
          </tr>))}
        </tbody>
      </table></div>
    )
  }
  return (
    <div>
      <div className="flex items-center gap-x-4 gap-y-1 flex-wrap text-[10px] font-mono mb-2" style={{ color: INK.secondary }}>
        <span className="inline-flex items-center gap-1.5"><Swatch color={C.series} />p50</span>
        <span className="inline-flex items-center gap-1.5"><Swatch color={C.series} opacity={0.4} />p95</span>
        <span className="inline-flex items-center gap-1.5"><Swatch color={INK.secondary} kind="tick" />max</span>
        <span className="ml-auto" style={{ color: INK.muted }}>click a tool for its slowest calls · scale 0–{fmtMs(max)}</span>
      </div>
      <div className="space-y-0.5">
        {rows.map((r) => {
          const maxPct = Math.min(100, pctOf(r.max_ms, max))
          const isOpen = open === r.name
          const lines = [[fmtMs(r.p50_ms), 'p50'], [fmtMs(r.p95_ms), 'p95'], [fmtMs(r.max_ms), 'max'],
            [String(num(r.calls)), `call${num(r.calls) === 1 ? '' : 's'} of ${r.name}`]]
          return (
            <div key={r.name}>
              <button type="button" aria-expanded={isOpen} onClick={() => setOpen(isOpen ? null : r.name)}
                aria-label={`${r.name}: p50 ${fmtMs(r.p50_ms)}, p95 ${fmtMs(r.p95_ms)}, ${num(r.calls)} calls`}
                className="w-full grid grid-cols-[minmax(90px,160px)_1fr_auto] items-center gap-3 py-1 rounded hover:bg-white/[0.03] focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400/60 text-left"
                {...tipProps(setTip, lines)}>
                <span className="text-[11px] font-mono text-white truncate" title={r.name}>{isOpen ? '▾' : '▸'} {r.name}</span>
                <span className="relative h-3 border-l" style={{ borderColor: INK.grid }}>
                  {r.p95Pct > r.p50Pct ? (
                    <span className="absolute top-0 h-3 rounded-r" style={{ left: `${r.p50Pct}%`, width: `${r.p95Pct - r.p50Pct}%`, background: C.series, opacity: 0.4 }} />
                  ) : null}
                  {r.p50Pct > 0 ? (
                    <span className={`absolute left-0 top-0 h-3 ${r.p95Pct > r.p50Pct ? '' : 'rounded-r'}`} style={{ width: `${r.p50Pct}%`, background: C.series }} />
                  ) : null}
                  {maxPct > r.p95Pct ? (
                    <span className="absolute top-[-2px] h-4 w-[2px]" style={{ left: `calc(${maxPct}% - 1px)`, background: INK.secondary }} />
                  ) : null}
                </span>
                <span className="text-[10px] font-mono whitespace-nowrap tabular-nums" style={{ color: INK.secondary }}>
                  {fmtMs(r.p95_ms)} p95 · {num(r.calls)}×
                </span>
              </button>
              {isOpen ? <div className="pl-4 pb-2"><SlowestCalls tool={r} runId={runId} /></div> : null}
            </div>
          )
        })}
      </div>
    </div>
  )
}

/* Errors per tool: count, a rate bar (critical hue + ✕ icon; rate on a 0–100% scale), tracked share. */
function ToolFailures({ tools, failureData, setTip }) {
  const notice = failureNotice(failureData)
  const rows = arr(tools)
  const f = useTableFilter(rows, ['name'], { noun: 'tool' })
  if (failureData === 'not_recorded' || !failureData) {
    return <div className="text-xs font-mono py-2" style={{ color: INK.secondary }}>{notice}</div>
  }
  const sorted = [...f.shown].sort((a, b) => num(b.errors) - num(a.errors) || num(b.error_rate) - num(a.error_rate))
  return (
    <div>
      {notice ? <div className="text-[11px] font-mono mb-2" style={{ color: INK.muted }}>{notice}</div> : null}
      <div className="overflow-x-auto">{f.bar ? <div className="mb-2">{f.bar}</div> : null}<table className="w-full text-[11px] font-mono">
        <thead style={{ color: INK.muted }}><tr><th className={th}>Tool</th><th className={th}>Errors</th><th className={`${th} w-1/2`}>Error rate</th><th className={th}>Tracked calls</th></tr></thead>
        <tbody>
          {sorted.map((t) => {
            const tracked = !!t.error_tracked
            const pct = tracked ? pctOf(num(t.error_rate) * 100, 100) : 0
            return (
              <tr key={t.name} className="border-t border-white/5" style={{ color: INK.secondary }}>
                <td className={`${td} text-white`}>{t.name}</td>
                <td className={td}>{tracked ? (num(t.errors) ? <span className="text-white"><span aria-hidden="true" style={{ color: C.critical }}>✕ </span>{num(t.errors)}</span> : '0') : '-'}</td>
                <td className={td}>
                  {tracked ? (
                    <span className="flex items-center gap-2" tabIndex={0}
                      {...tipProps(setTip, [[fmtErrorRate(t), `error rate of ${t.name}`], [`${num(t.errors)} / ${num(t.tracked_calls)}`, 'errors / tracked calls']])}>
                      <span className="relative h-2.5 flex-1 border-l" style={{ borderColor: INK.grid }}>
                        {pct > 0 ? <span className="absolute left-0 top-0 h-2.5 rounded-r" style={{ width: `${pct}%`, background: C.critical }} /> : null}
                      </span>
                      <span className="w-14 text-right">{fmtErrorRate(t)}</span>
                    </span>
                  ) : <span style={{ color: INK.muted }}>not recorded</span>}
                </td>
                <td className={td}>{num(t.tracked_calls)} / {num(t.calls)}</td>
              </tr>
            )
          })}
        </tbody>
      </table></div>
    </div>
  )
}

function StatusBadge({ status }) {
  const s = agentStatusStyle(status)
  return (
    <span className="inline-flex items-center gap-1 text-[10px] font-mono px-1.5 py-0.5 rounded border" title={s.title || ''}
      style={{ borderColor: `${s.color}66`, color: '#ffffff' }}>
      <span aria-hidden="true" style={{ color: s.color }}>{s.icon}</span>{s.label}
    </span>
  )
}

/* Proxy-internal errors (a AQ step failed, the request continued unchanged): neutral, never a failure. */
function CcErrorBadge({ n }) {
  if (!num(n)) return null
  return (
    <span className="inline-flex items-center gap-1 text-[10px] font-mono px-1.5 py-0.5 rounded border border-white/15 ml-1"
      title="AgentQila steps that failed while the request continued unchanged (not the agent's failure)"
      style={{ color: INK.secondary }}>AQ error {num(n)}</span>
  )
}

/* One row per agent (main first): status, a small duration bar, requests, cost, tool calls/errors, flags. */
function Agents({ agents, runId, setTip }) {
  const list = agentsNewestFirst(agents)
  const f = useTableFilter(list, ['title', 'run_id', a => (a.main ? 'main agent' : ''), a => agentStatusStyle(a.status).label], { noun: 'agent' })
  if (!list.length) return <div className="text-xs font-mono" style={{ color: INK.muted }}>No agents.</div>
  const maxDur = Math.max(0, ...list.map((a) => num(a.duration_s)))
  return (
    <div className="overflow-x-auto">
      {f.bar ? <div className="mb-2">{f.bar}</div> : null}
      <table className="w-full text-[11px] font-mono">
        <thead style={{ color: INK.muted }}>
          <tr><th className={th}>Status</th><th className={th}>Agent</th><th className={th}>Duration</th><th className={th}>Requests</th>
            <th className={th}>Cost</th><th className={th}>Tools</th><th className={th}>Tool errors</th><th className={th}>Cache misses</th>
            <th className={th}>Warned / blocked</th></tr>
        </thead>
        <tbody>
          {f.shown.map((a) => (
            <tr key={a.run_id} className="border-t border-white/5" style={{ color: INK.secondary }}>
              <td className={td}><StatusBadge status={a.status} /><CcErrorBadge n={a.cc_errors} /></td>
              <td className="py-1.5 pr-3 max-w-[280px] truncate">
                {a.main
                  ? <span className="text-white" title={a.title}>main agent{a.title ? ` · ${a.title}` : ''}</span>
                  : <Link to={runTabUrl(a.run_id, 'health')} className="text-cyan-300 hover:underline" title={a.title}>{a.title || a.run_id.slice(0, 8)}</Link>}
              </td>
              <td className={td}>
                <span className="flex items-center gap-2" tabIndex={0} {...tipProps(setTip, [[fmtDuration(a.duration_s), 'duration'], [fmtWhen(a.started_at), 'started']])}>
                  <span className="relative inline-block h-2 w-20 border-l" style={{ borderColor: INK.grid }}>
                    {num(a.duration_s) > 0 ? <span className="absolute left-0 top-0 h-2 rounded-r" style={{ width: `${pctOf(a.duration_s, maxDur)}%`, background: C.series }} /> : null}
                  </span>
                  <span>{fmtDuration(a.duration_s)}</span>
                </span>
              </td>
              <td className={td}>{num(a.requests)}</td>
              <td className={td}>{fmtUsd(a.cost_usd)}</td>
              <td className={td}>{num(a.tool_calls)}</td>
              <td className={td}>{fmtToolErrors(a.tool_errors, a.tracked_tool_calls, a.tool_calls)}</td>
              <td className={td}>{num(a.cache_misses)}</td>
              <td className={td}>{num(a.warned)} / {num(a.blocked)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="text-[10px] font-mono mt-2" style={{ color: INK.muted }}>
        Column definitions <InfoTip label="About the agent columns">Tools and tool errors count the agent's own tool calls, not Task/agent calls · failed = a blocked request, its
        last tool call errored, or its Task call ended unsuccessfully · unknown = no error data recorded · AQ error =
        an AgentQila step failed and the request continued unchanged (not a failure)</InfoTip>
      </div>
    </div>
  )
}

/* Columns per turn (duration); wrong turns in the critical hue with a ▲ marker; click → the turn on the Timeline. */
function TurnHealth({ turns, runId, setTip, asTable }) {
  const bars = useMemo(() => turnHealthBars(turnsNewestFirst(turns)), [turns])
  const chartBars = useMemo(() => [...bars].reverse(), [bars])  // the chart keeps time flowing left to right
  const f = useTableFilter(bars, [b => turnLabel(b.turn_seq), b => String(b.turn_seq), b => (b.wrong ? fmtReasons(b.reasons) : '')], { noun: 'turn' })
  if (!bars.length) return <div className="text-xs font-mono" style={{ color: INK.muted }}>No turns recorded for this run.</div>
  const wrong = bars.filter((b) => b.wrong).length
  if (asTable) {
    return (
      <div className="overflow-x-auto">{f.bar ? <div className="mb-2">{f.bar}</div> : null}<table className="w-full text-[11px] font-mono">
        <thead style={{ color: INK.muted }}><tr><th className={th}>Turn</th><th className={th}>Duration</th><th className={th}>Requests</th><th className={th}>Tool calls</th><th className={th}>Tool errors</th><th className={th}>Retries</th><th className={th}>AQ errors</th><th className={th}>Wrong</th></tr></thead>
        <tbody>{f.shown.map((b) => (
          <tr key={b.turn_seq} className="border-t border-white/5" style={{ color: INK.secondary }}>
            <td className={td}><Link to={runTabUrl(runId, 'timeline', { turn: b.turn_seq })} className="text-cyan-300 hover:underline">{turnLabel(b.turn_seq)}</Link></td>
            <td className={td}>{fmtDuration(b.duration_s)}</td><td className={td}>{num(b.requests)}</td><td className={td}>{num(b.tool_calls)}</td>
            <td className={td}>{fmtToolErrors(b.tool_errors, b.tracked_tool_calls, b.tool_calls)}</td><td className={td}>{num(b.retries)}</td>
            <td className={td}>{num(b.cc_errors)}</td>
            <td className={td}>{b.wrong ? <span className="text-white"><span aria-hidden="true" style={{ color: C.critical }}>▲ </span>{fmtReasons(b.reasons)}</span> : '-'}</td>
          </tr>))}
        </tbody>
      </table></div>
    )
  }
  const maxDur = Math.max(...chartBars.map((b) => num(b.duration_s)))
  return (
    <div>
      <div className="flex items-center gap-x-4 gap-y-1 flex-wrap text-[10px] font-mono mb-2" style={{ color: INK.secondary }}>
        <span className="inline-flex items-center gap-1.5"><Swatch color={C.series} />turn duration</span>
        <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" style={{ color: C.critical }}>▲</span><Swatch color={C.critical} />wrong turn ({wrong})</span>
        <span className="ml-auto" style={{ color: INK.muted }}>max {fmtDuration(maxDur)} · click a turn to open it on the Timeline</span>
      </div>
      <div className="overflow-x-auto">
        <div className="flex items-end gap-[2px] h-40 border-b min-w-full" style={{ borderColor: INK.grid, width: Math.max(bars.length * 26, 100) }}>
          {chartBars.map((b) => {
            const color = b.wrong ? C.critical : C.series
            const lines = [[fmtDuration(b.duration_s), turnLabel(b.turn_seq)],
              [String(num(b.requests)), 'requests'], [String(num(b.tool_calls)), 'tool calls'],
              [fmtToolErrors(b.tool_errors, b.tracked_tool_calls, b.tool_calls), 'tool errors']]
            if (b.wrong) lines.push([fmtReasons(b.reasons), 'went wrong'])
            if (num(b.cc_errors)) lines.push([String(num(b.cc_errors)), 'AQ errors (request continued)'])
            return (
              <Link key={b.turn_seq} to={runTabUrl(runId, 'timeline', { turn: b.turn_seq })}
                aria-label={`${turnLabel(b.turn_seq)}: ${fmtDuration(b.duration_s)}${b.wrong ? `, wrong: ${fmtReasons(b.reasons)}` : ''}`}
                className="flex-1 min-w-[8px] max-w-[24px] h-full flex flex-col justify-end items-center rounded-t hover:bg-white/[0.04] focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400/60"
                {...tipProps(setTip, lines)}>
                {b.wrong ? <span aria-hidden="true" className="text-[9px] leading-none mb-0.5" style={{ color: C.critical }}>▲</span> : null}
                <span className="w-full rounded-t" style={{ height: `${Math.max(b.heightPct, 1)}%`, background: color }} />
              </Link>
            )
          })}
        </div>
        <div className="flex gap-[2px] mt-1 text-[9px] font-mono" style={{ color: INK.muted, width: Math.max(bars.length * 26, 100) }}>
          {chartBars.map((b, i) => (
            <span key={b.turn_seq} className="flex-1 min-w-[8px] max-w-[24px] text-center">
              {i === 0 || i === bars.length - 1 || b.turn_seq % 5 === 0 ? turnTick(b.turn_seq) : ''}
            </span>
          ))}
        </div>
      </div>
    </div>
  )
}

/* Health tab: tool latency and failures, agents, per-turn health (GET /api/runs/{id}/health). */
export default function RunHealthTab({ runId }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [state, setState] = useState({ runId: null, data: null, error: null })
  const [tip, setTip] = useState(null)
  const [asTable, setAsTable] = useState(false)

  const [again, setAgain] = useState(0)
  const busy = useRef(false)      // a fetch is in flight
  const pending = useRef(false)   // live events arrived meanwhile: fetch once more when it ends
  const live = useRef(true)

  useEffect(() => () => { live.current = false }, [])

  // Refetched on live events, never while a fetch is in flight (one follow-up fetch instead); a failed refresh
  // keeps what is shown. The tab is keyed by run id (RunPage), and results are stored with their run id.
  useEffect(() => {
    if (busy.current) { pending.current = true; return }
    busy.current = true
    fetchJson(`/api/runs/${runId}/health`)
      .then((d) => { if (live.current) setState({ runId, data: d, error: null }) })
      .catch((e) => { if (live.current) setState((cur) => ({ runId, data: cur.runId === runId ? cur.data : null, error: errText(e) })) })
      .finally(() => {
        busy.current = false
        if (pending.current && live.current) { pending.current = false; setAgain((n) => n + 1) }
      })
  }, [runId, debounced, again])

  // The tooltip follows the pointer: any page scroll clears it.
  useEffect(() => {
    const clear = () => setTip(null)
    window.addEventListener('scroll', clear, { passive: true, capture: true })
    return () => window.removeEventListener('scroll', clear, { capture: true })
  }, [])

  const cur = state.runId === runId ? state : { data: null, error: null }
  const data = cur.data
  if (cur.error && !data) return <div className="text-xs text-red-400 font-mono">{cur.error}</div>
  if (!data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading health…</div>
  const tools = arr(data.tools)
  const turns = arr(data.turns)
  const wrong = turns.filter((t) => t.wrong).length
  const failedAgents = arr(data.agents).filter((a) => a.status === 'failed').length
  const toggle = (
    <button type="button" onClick={() => setAsTable((v) => !v)} className="text-[11px] font-mono text-cyan-300 hover:underline">
      {asTable ? 'show charts' : 'show as tables'}
    </button>
  )
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-3 text-[11px] font-mono flex-wrap" style={{ color: INK.secondary }}>
        <span>
          {tools.length} tool{tools.length === 1 ? '' : 's'} · {turns.length} turn{turns.length === 1 ? '' : 's'} · {wrong} wrong
          {wrongTurnsNote(data.failure_data) ? <span style={{ color: INK.muted }}> ({wrongTurnsNote(data.failure_data)})</span> : null}
          {' · '}{failedAgents} failed agent{failedAgents === 1 ? '' : 's'}
        </span>
        <span className="ml-auto">{toggle}</span>
      </div>
      {cur.error ? <div className="text-xs text-red-400 font-mono">Refresh failed: {cur.error}</div> : null}
      {data.truncated ? <div className="text-[10px] font-mono text-amber-300">Very large run: turn and agent figures cover the earliest rows only; tool latency covers every call.</div> : null}
      <Section title="Tool latency" subtitle="per tool · p50 / p95 / max">
        <ToolLatency tools={tools} runId={runId} setTip={setTip} asTable={asTable} />
      </Section>
      <Section title="Tool failures" subtitle="errors and error rate per tool">
        <ToolFailures tools={tools} failureData={data.failure_data} setTip={setTip} />
      </Section>
      <Section title="Agents" subtitle="main agent and subagent runs">
        <Agents agents={data.agents} runId={runId} setTip={setTip} />
      </Section>
      <Section title="Turn health" subtitle="duration per turn · wrong turns marked">
        <TurnHealth turns={turns} runId={runId} setTip={setTip} asTable={asTable} />
      </Section>
      <Tooltip tip={tip} />
    </div>
  )
}
