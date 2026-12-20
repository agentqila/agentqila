import React from 'react'
import { Link } from 'react-router-dom'
import useLoad from './useLoad'
import StatTile from './StatTile'
import { fetchJson } from '../../runsShared'
import * as v from '../../ds/evaluationJudging'

const BADGE = { mechanical: 'border-emerald-500/30 text-emerald-300', heuristic: 'border-amber-500/30 text-amber-300', judged: 'border-sky-500/30 text-sky-300' }

export const BasisBadge = ({ row }) => (
  <span title={row.note} className={`inline-block px-1.5 py-0.5 rounded-full border cc-text-label font-mono ${BADGE[row.basis] || 'border-white/10 text-gray-300'}`} data-testid="basis-badge">{row.badge}</span>
)

/** GET /api/eval/agentic-summary for a window (and the period before it when `offset` is set). */
export const useAgentic = opts => useLoad(() => fetchJson(v.agenticUrl(opts)), [opts.window, opts.namespace || '', opts.agent || '', opts.offset || ''], { soft: null })

/** The rows of the Quality score card: value, n, a mechanical / heuristic / judged badge, 'No data' with the reason when n is 0,
 *  and a link to the evidence page. Nothing here estimates a figure. */
export function AgenticList({ body, ids }) {
  const rows = v.cardRows(body, ids)
  return (
    <ul className="mt-1 space-y-1.5 text-xs font-mono" data-testid="agentic-rows">
      {rows.map(r => (
        <li key={r.key} data-testid={`agentic-${r.key}`}>
          <div className="flex items-center gap-2 flex-wrap">
            <Link to={r.to} className="flex-1 min-w-[6rem] text-gray-300 hover:text-cyan-300 hover:underline" title={`Evidence: ${r.source}`}>{r.label}</Link>
            <span className={`w-16 text-right ${r.has ? 'text-gray-100' : 'text-gray-500'}`}>{r.value}</span>
            <span className="w-16 text-gray-500">{r.nText}</span>
            <span className="w-24 text-right"><BasisBadge row={r} /></span>
          </div>
          {!r.has ? <div className="pl-1 cc-text-label text-gray-500 break-words">{r.reason}</div> : null}
        </li>
      ))}
    </ul>
  )
}

const Dot = ({ tone }) => <span className={`inline-block w-2 h-2 rounded-full shrink-0 ${v.toneClass(tone)}`} data-testid="tone-dot" data-tone={tone || 'none'} aria-label={tone ? `${tone} against its threshold` : 'no threshold'} />

function MeasuredRow({ r }) {
  return (
    <li data-testid={`agentic-${r.key}`} className="flex items-center gap-2 flex-wrap" title={v.rowHover(r)}>
      <Dot tone={r.tone} />
      <Link to={r.to} className="w-40 text-gray-200 hover:text-cyan-300 hover:underline">{r.label}</Link>
      <span className="flex-1 min-w-[5rem] h-1.5 rounded bg-white/10 overflow-hidden" aria-hidden="true"><span className={`block h-full ${v.toneClass(r.tone)}`} style={{ width: `${r.bar}%` }} /></span>
      <span className="w-12 text-right text-gray-100">{r.value}</span>
      <span className="w-20 text-gray-500">{r.nText}</span>
      <span className="w-20 text-right"><BasisBadge row={r} /></span>
    </li>
  )
}

const QuietRow = ({ r, why }) => (
  <li data-testid={`agentic-${r.key}`} className="flex items-baseline gap-2 flex-wrap text-gray-500" title={v.rowHover(r)}>
    <span className="w-40">{r.label}</span>
    {why ? <span className="cc-text-label flex-1 min-w-[8rem] break-words">{why}</span> : null}
  </li>
)

/** The Agentic quality panel body: Measured now / Needs content judging (one banner) / Not recorded in this window. The server
 *  assigns each figure its group and tone; one friendly line replaces the list when nothing is measured. */
export function AgenticPanel({ body, ids }) {
  const g = v.panelGroups(body, ids)
  const Title = ({ children }) => <h4 className="cc-text-label font-mono uppercase tracking-wide text-gray-400 mt-3 mb-1">{children}</h4>
  return (
    <div className="text-xs font-mono" data-testid="agentic-panel">
      {g.empty ? <p className="text-gray-300 mt-1" data-testid="agentic-empty">{g.emptyLine}</p> : null}
      {g.empty ? null : g.measured.length ? (<><Title>Measured now</Title><ul className="space-y-1.5" data-testid="agentic-measured">{g.measured.map(r => <MeasuredRow key={r.key} r={r} />)}</ul></>) : null}
      {!g.empty && g.needsContent.length ? (
        <>
          <Title>Needs content judging</Title>
          {g.banner ? <p className="text-gray-300" data-testid="agentic-banner">{g.banner.reason} <Link to={g.banner.to} className="text-cyan-300 hover:underline">{g.banner.link_label}</Link></p> : null}
          <ul className="mt-1 space-y-0.5" data-testid="agentic-needs-content">{g.needsContent.map(r => <QuietRow key={r.key} r={r} />)}</ul>
        </>
      ) : null}
      {!g.empty && g.notRecorded.length ? (
        <>
          <Title>Not recorded in this window</Title>
          <ul className="space-y-1" data-testid="agentic-not-recorded">{g.notRecorded.map(r => <QuietRow key={r.key} r={r} why={[r.reason, r.producedBy && `Needs: ${r.producedBy}`].filter(Boolean).join(' ')} />)}</ul>
        </>
      ) : null}
    </div>
  )
}

export function QualityRows({ namespace = '' }) {
  const [s] = useAgentic({ window: '7d', namespace })
  if (s.error && !s.data) return <div className="cc-text-label text-amber-300 font-mono mt-1" role="status">The figures could not be read: {s.error}</div>
  if (!s.data) return <div className="cc-text-label text-cyan-400 font-mono animate-pulse mt-1">Loading…</div>
  return <AgenticList body={s.data} />
}

/** The namespace Quality score tile: the first figure that has data (never a made-up combined score), else No data with the reason. */
export function QualityKpi({ namespace = '' }) {
  const [s] = useAgentic({ window: '7d', namespace })
  const h = s.data ? v.headline(s.data) : null
  return (
    <StatTile testid="home-quality-kpi" label="Quality score" value={h ? h.value : '—'}
      badge={h && h.has ? <BasisBadge row={h} /> : null}
      sub={h ? (h.has ? <span>{h.label} · {h.nText} · <Link to={h.to} className="text-cyan-300 hover:underline">evidence</Link></span> : `No data: ${h.reason}`) : 'Loading…'}
      guide={{ answers: 'Are answers good enough?', watch: 'below 85 or falling', healthy: !!(h && h.has), action: { label: 'Open evaluation', to: '/quality/results' } }} />
  )
}

const TREND_IDS = [['tool_success', 'Tool success'], ['no_rework', 'No rework loops'], ['cache_read_share', 'Cache reads'], ['plan_adherence', 'Plan adherence'], ['task_completion', 'Task completion']]

/** Last 7 days against the 7 days before: each tile shows value, n, basis, and a word for the change, or why there is no comparison. */
export function AgenticTrends({ namespace = '' }) {
  const [now] = useAgentic({ window: '7d', namespace })
  const [before] = useAgentic({ window: '7d', namespace, offset: '7d' })
  const by = b => Object.fromEntries(((b && b.metrics) || []).map(m => [m.metric, m]))
  const a = by(now.data), p = by(before.data)
  return (
    <div className="grid grid-cols-2 lg:grid-cols-5 gap-3" data-testid="agentic-trends">
      {TREND_IDS.map(([id, label]) => {
        const row = a[id] ? v.agenticRow(a[id]) : null
        const ch = v.periodChange(a[id], p[id])
        return (
          <StatTile key={id} testid={`trend-${id}`} label={label} value={row ? row.value : '—'} badge={row ? <BasisBadge row={row} /> : null}
            sub={row ? (row.has ? `${row.nText} · ${ch.text}` : `No data: ${row.reason}`) : 'Loading…'} />
        )
      })}
    </div>
  )
}
