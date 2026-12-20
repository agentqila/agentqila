import React, { useId, useState } from 'react'
import { colorOf, modelName, fmtUsd, fmtMs, fmtPct, fmtInt, OTHER } from '../../ds/modelAnalytics'

// Hand-drawn SVG charts for Cost > By model (they render on the server too, which the render tests use). Every chart sits in a
// ChartCard: the question it answers, an aria-label summary, a legend for two or more series, a "Show as table" toggle,
// and, with nothing to draw, "No data in this window" and the reason. Marks are thin, a series is never colour alone
// (legend + table), a gap is a gap (null) and never a zero. Numbers use tabular figures.

const W = 640, H = 190, PL = 48, PR = 8, PT = 8, PB = 22
const SURFACE = 'var(--mv-surface, #0b0f14)'
const GRID = 'var(--mv-grid, rgba(255,255,255,0.08))'
const INK = 'var(--mv-ink2, #9ca3af)'

const niceMax = (v) => {
  if (!(v > 0)) return 1
  const p = Math.pow(10, Math.floor(Math.log10(v)))
  const n = v / p
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p
}

/* The card around a chart. props: title, question, summary (aria-label), empty ({title, reason} or null), legend
   ([{key, label, color}]), table ({columns: [], rows: [[]]}), children (the chart), testid. */
export function ChartCard({ title, question, summary, empty, legend, table, children, testid }) {
  const [asTable, setAsTable] = useState(false)
  const tid = useId()
  return (
    <figure className="glass-card p-4 flex flex-col min-w-0 h-full" data-testid={testid}>
      <figcaption className="space-y-0.5">
        <div className="flex items-start justify-between gap-2">
          <h4 className="text-xs font-bold text-gray-200">{title}</h4>
          {!empty && table ? (
            <button type="button" aria-pressed={asTable} aria-controls={tid} onClick={() => setAsTable((v) => !v)} data-testid="show-as-table"
              className="text-[10px] font-mono text-cyan-300 hover:underline whitespace-nowrap">{asTable ? 'Show as chart' : 'Show as table'}</button>
          ) : null}
        </div>
        <p className="text-[10px] text-gray-500 font-mono">{question}</p>
      </figcaption>
      <div id={tid} className="mt-2 flex-1 min-w-0" role="group" aria-label={summary}>
        {empty ? (
          <div className="h-28 flex flex-col items-center justify-center text-center gap-1" data-testid="chart-empty">
            <span className="text-xs font-mono text-gray-300">{empty.title}</span>
            <span className="text-[11px] font-mono text-gray-500 max-w-md">{empty.reason}</span>
          </div>
        ) : asTable && table ? <DataTable {...table} summary={summary} /> : (
          children
        )}
      </div>
      {!empty && legend && legend.length >= 2 ? <Legend items={legend} /> : null}
    </figure>
  )
}

export function Legend({ items }) {
  return (
    <ul className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[10px] font-mono text-gray-400" data-testid="chart-legend">
      {items.map((it) => (
        <li key={it.key} className="flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block w-2.5 h-2.5 rounded-sm" style={{ background: it.color }} />
          <span>{it.label}</span>
        </li>
      ))}
    </ul>
  )
}

function DataTable({ columns, rows, summary }) {
  return (
    <div className="overflow-x-auto max-h-64 overflow-y-auto">
      <table className="w-full text-[11px] font-mono tabular-nums" aria-label={`Data of: ${summary}`}>
        <thead className="text-gray-500"><tr>{columns.map((c, i) => <th key={c} scope="col" className={`font-normal ${i ? 'text-right' : 'text-left'}`}>{c}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i} className="text-gray-300">{r.map((c, j) => (j ? <td key={j} className="text-right">{c}</td> : <th key={j} scope="row" className="text-left font-normal">{c}</th>))}</tr>)}</tbody>
      </table>
    </div>
  )
}

function Axes({ max, fmt, n, labels, plotW, plotH }) {
  const ticks = [0, max / 2, max]
  return (
    <g>
      {ticks.map((t, i) => {
        const y = PT + plotH - (t / max) * plotH
        return (
          <g key={i}>
            <line x1={PL} x2={W - PR} y1={y} y2={y} stroke={GRID} strokeWidth="1" />
            <text x={PL - 6} y={y + 3} textAnchor="end" fontSize="9" fill={INK} className="tabular-nums">{fmt(t)}</text>
          </g>
        )
      })}
      {n > 0 ? <text x={PL} y={H - 6} fontSize="9" fill={INK}>{labels[0]}</text> : null}
      {n > 1 ? <text x={W - PR} y={H - 6} fontSize="9" fill={INK} textAnchor="end">{labels[n - 1]}</text> : null}
    </g>
  )
}

/* Stacked columns: `points` [{label, values: {key: number|null}, total}], `keys` the stack order, `colors` {key: css colour}. */
export function StackedColumns({ points, keys, colors, fmt = (v) => fmtUsd(v, 2), unit = '' }) {
  const [active, setActive] = useState(-1)
  const n = points.length
  const plotW = W - PL - PR, plotH = H - PT - PB
  const max = niceMax(Math.max(0, ...points.map((p) => p.total || 0)))
  const band = n ? plotW / n : plotW
  const bw = Math.max(2, band * 0.72)
  const ap = active >= 0 ? points[active] : null
  const readout = ap ? `${ap.label}: ${ap.total == null ? 'no calls' : `${fmt(ap.total)}${unit} total`}${keys.filter((k) => ap.values[k] != null).map((k) => ` · ${modelName(k)} ${fmt(ap.values[k])}`).join('')}` : 'Hover or focus a column to read it.'
  return (
    <div>
      <div className="text-[10px] font-mono text-gray-400 min-h-[1.5rem] break-words tabular-nums" data-testid="chart-readout">{readout}</div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" role="img" aria-hidden="true" focusable="false">
        <Axes max={max} fmt={fmt} n={n} labels={points.map((p) => p.label)} plotW={plotW} plotH={plotH} />
        {points.map((p, i) => {
          let y = PT + plotH
          const x = PL + i * band + (band - bw) / 2
          return (
            <g key={p.label + i} onMouseEnter={() => setActive(i)} onMouseLeave={() => setActive(-1)} onFocus={() => setActive(i)} onBlur={() => setActive(-1)} tabIndex={p.total != null ? 0 : -1}>
              <rect x={PL + i * band} y={PT} width={band} height={plotH} fill="transparent" />
              {keys.map((k) => {
                const v = p.values[k]
                if (v == null || v <= 0) return null
                const h = Math.max(1, (v / max) * plotH)
                y -= h
                return <rect key={k} x={x} y={y} width={bw} height={h} rx="1.5" style={{ fill: colorOf(colors, k) }} stroke={SURFACE} strokeWidth="1" />
              })}
            </g>
          )
        })}
      </svg>
    </div>
  )
}

/* Lines: `points` [{label, values: {key: number|null}}]; a null breaks the line, a lone point is a marker. */
export function Lines({ points, keys, colors, fmt = fmtMs, zeroBased = true, extraMax }) {
  const [active, setActive] = useState(-1)
  const n = points.length
  const plotW = W - PL - PR, plotH = H - PT - PB
  const all = points.flatMap((p) => keys.map((k) => p.values[k]).filter((v) => v != null))
  const max = niceMax(Math.max(0, extraMax || 0, ...all))
  const x = (i) => PL + (n > 1 ? (i / (n - 1)) * plotW : plotW / 2)
  const y = (v) => PT + plotH - (v / max) * plotH
  const ap = active >= 0 ? points[active] : null
  const readout = ap ? `${ap.label}${keys.filter((k) => ap.values[k] != null).map((k) => ` · ${modelName(k)} ${fmt(ap.values[k])}`).join('') || ': no data'}` : 'Hover or focus a point to read it.'
  return (
    <div>
      <div className="text-[10px] font-mono text-gray-400 min-h-[1.5rem] break-words tabular-nums" data-testid="chart-readout">{readout}</div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" aria-hidden="true" focusable="false">
        <Axes max={max} fmt={fmt} n={n} labels={points.map((p) => p.label)} plotW={plotW} plotH={plotH} />
        {keys.map((k) => {
          const segs = []
          let cur = []
          points.forEach((p, i) => { if (p.values[k] == null) { if (cur.length) segs.push(cur); cur = [] } else cur.push([x(i), y(p.values[k])]) })
          if (cur.length) segs.push(cur)
          const c = colorOf(colors, k)
          return (
            <g key={k}>
              {segs.map((s, i) => (s.length > 1
                ? <polyline key={i} points={s.map((q) => q.join(',')).join(' ')} fill="none" style={{ stroke: c }} strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
                : <circle key={i} cx={s[0][0]} cy={s[0][1]} r="4" style={{ fill: c }} stroke={SURFACE} strokeWidth="2" />))}
            </g>
          )
        })}
        {points.map((p, i) => (
          <rect key={i} x={x(i) - Math.max(3, plotW / Math.max(n, 1) / 2)} y={PT} width={Math.max(6, plotW / Math.max(n, 1))} height={plotH} fill="transparent"
            tabIndex={keys.some((k) => p.values[k] != null) ? 0 : -1} onMouseEnter={() => setActive(i)} onMouseLeave={() => setActive(-1)} onFocus={() => setActive(i)} onBlur={() => setActive(-1)} />
        ))}
      </svg>
    </div>
  )
}

/* A donut of shares: `slices` [{model, value, share}]; the centre names the total. */
export function Donut({ slices, colors, centre, sub }) {
  const R = 52, r = 34, cx = 60, cy = 60
  let a0 = -Math.PI / 2
  const arcs = slices.map((s) => {
    const a1 = a0 + Math.min(s.share, 0.9999) * Math.PI * 2
    const large = a1 - a0 > Math.PI ? 1 : 0
    const p = (a, rad) => `${(cx + rad * Math.cos(a)).toFixed(2)} ${(cy + rad * Math.sin(a)).toFixed(2)}`
    const d = `M ${p(a0, R)} A ${R} ${R} 0 ${large} 1 ${p(a1, R)} L ${p(a1, r)} A ${r} ${r} 0 ${large} 0 ${p(a0, r)} Z`
    a0 = a1
    return { ...s, d }
  })
  return (
    <div className="flex flex-wrap items-center gap-4">
      <svg viewBox="0 0 120 120" className="w-32 h-32 shrink-0" aria-hidden="true" focusable="false">
        {arcs.map((s) => <path key={s.model} d={s.d} style={{ fill: colorOf(colors, s.model) }} stroke={SURFACE} strokeWidth="2" />)}
        <text x={cx} y={cy + 1} textAnchor="middle" fontSize="11" fill="#e5e7eb" className="tabular-nums font-bold">{centre}</text>
        <text x={cx} y={cy + 13} textAnchor="middle" fontSize="7" fill={INK}>{sub}</text>
      </svg>
      <ul className="text-[11px] font-mono text-gray-300 space-y-0.5 min-w-0" data-testid="share-list">
        {slices.map((s) => (
          <li key={s.model} className="flex items-center gap-2 min-w-0">
            <span aria-hidden="true" className="inline-block w-2.5 h-2.5 rounded-sm shrink-0" style={{ background: colorOf(colors, s.model) }} />
            <span className="truncate" title={modelName(s.model)}>{modelName(s.model)}</span>
            <span className="ml-auto tabular-nums text-gray-400">{fmtPct(s.share, s.share < 0.1 ? 1 : 0)}</span>
          </li>
        ))}
      </ul>
    </div>
  )
}

/* Horizontal bars for a short ranked list: rows [{label, value, text, note}]; one colour (the bar length is the encoding). */
export function HBars({ rows, color = 'var(--mv-s1, #3987e5)' }) {
  const max = Math.max(0, ...rows.map((r) => r.value || 0)) || 1
  return (
    <ul className="space-y-1.5" data-testid="hbars">
      {rows.map((r) => (
        <li key={r.key || r.label} className="text-[11px] font-mono">
          <div className="flex items-baseline gap-2 min-w-0">
            <span className="text-gray-300 truncate" title={r.label}>{r.label}</span>
            <span className="ml-auto tabular-nums text-gray-300 whitespace-nowrap">{r.text}</span>
          </div>
          <div className="h-1.5 rounded bg-white/5 mt-0.5" aria-hidden="true"><div className="h-1.5 rounded" style={{ width: `${Math.max(2, ((r.value || 0) / max) * 100)}%`, background: color }} /></div>
          {r.note ? <div className="text-[10px] text-gray-500">{r.note}</div> : null}
        </li>
      ))}
    </ul>
  )
}

/* The latency histogram: bins [{label, calls}]. */
export function Histogram({ bins, color = 'var(--mv-s1, #3987e5)' }) {
  const max = Math.max(1, ...bins.map((b) => b.calls))
  return (
    <div className="flex items-end gap-1 h-32" data-testid="histogram">
      {bins.map((b) => (
        <div key={b.label} className="flex-1 min-w-0 flex flex-col items-center justify-end h-full">
          <span className="text-[9px] font-mono text-gray-400 tabular-nums">{b.calls ? fmtInt(b.calls) : ''}</span>
          <div className="w-full rounded-t" style={{ height: `${(b.calls / max) * 78}%`, minHeight: b.calls ? 2 : 0, background: color }} aria-hidden="true" />
          <span className="text-[9px] font-mono text-gray-500 text-center leading-tight mt-1 break-words">{b.label}</span>
        </div>
      ))}
    </div>
  )
}

export { OTHER }
