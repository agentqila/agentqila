/*
 * TraceTiming: one request's time spans as a waterfall under the Execution Trace flow graph.
 *   AQ pre-processing (with each component's own duration beneath it), wait for first byte, streaming, total.
 * Older requests (no timing block) show only the components' recorded durations and say when timing started.
 * Rows and colours come from traceTiming.js (pure, tested); every bar has a text label and its value, so the
 * value column doubles as the table view.
 */
import React, { useMemo, useState } from 'react'
import { timingRows, barGeom, fmtMsFine, windowTimingRows } from '../traceTiming'

const INK = { primary: '#e5e7eb', secondary: '#9ca3af', muted: '#6b7280', grid: 'rgba(255,255,255,0.06)' }
const TICKS = [0, 0.25, 0.5, 0.75, 1]

function fmtDate(iso) {
  const t = Date.parse(iso || '')
  return isFinite(t) ? new Date(t).toLocaleString('en-US', { hour12: false, month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : ''
}

/* One waterfall on one axis (0..scale ms): label | bar track | value. Hover/focus a row for its tooltip. */
function Waterfall({ rows, scale, label, sequential = false }) {
  const [hover, setHover] = useState(null)
  return (
    <div className="font-mono" style={{ fontSize: 11 }} role="group" aria-label={label}>
      {rows.map((r) => {
        const g = barGeom(r, scale)
        const on = hover === r.key
        // Component bars are laid end to end (their real start times are not recorded): no "starts at" there.
        const tip = `${r.label}: ${fmtMsFine(r.ms)}${sequential ? ' (position in sequence, not actual start time)'
          : r.start > 0 ? ` (starts at ${fmtMsFine(r.start)})` : ''}`
        return (
          <div key={r.key} tabIndex={0} aria-label={tip}
            onMouseEnter={() => setHover(r.key)} onMouseLeave={() => setHover(null)}
            onFocus={() => setHover(r.key)} onBlur={() => setHover(null)}
            style={{ display: 'grid', gridTemplateColumns: '190px 1fr 64px', alignItems: 'center', columnGap: 10,
              minHeight: 20, outline: 'none', borderRadius: 4, background: on ? 'rgba(255,255,255,0.04)' : 'transparent' }}>
            <div style={{ color: INK.primary, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }} title={r.label}>
              {r.label}
            </div>
            <div style={{ position: 'relative', height: 16 }}>
              {TICKS.map((f) => (
                <div key={f} style={{ position: 'absolute', left: `${f * 100}%`, top: 0, bottom: 0, width: 1, background: INK.grid }} />
              ))}
              <div style={{ position: 'absolute', left: `${g.left}%`, width: `${g.width}%`, top: '50%',
                height: r.key === 'total' ? 3 : 8, transform: 'translateY(-50%)', borderRadius: 4,
                background: r.color, minWidth: r.ms > 0 ? 2 : 0 }} />
              {on ? (
                <div role="tooltip" style={{ position: 'absolute', bottom: '100%', marginBottom: 4,
                  left: `${Math.min(g.left, 70)}%`, zIndex: 10, background: '#111827', border: '1px solid rgba(255,255,255,0.12)',
                  color: INK.primary, padding: '3px 6px', borderRadius: 4, fontSize: 10, whiteSpace: 'nowrap', pointerEvents: 'none' }}>
                  {tip}
                </div>
              ) : null}
            </div>
            <div style={{ textAlign: 'right', color: INK.secondary }}>{fmtMsFine(r.ms)}</div>
          </div>
        )
      })}
      <div style={{ display: 'grid', gridTemplateColumns: '190px 1fr 64px', columnGap: 10 }}>
        <div />
        <div style={{ position: 'relative', height: 14 }}>
          {TICKS.map((f) => (
            <div key={f} style={{ position: 'absolute', left: `${f * 100}%`, top: 2, fontSize: 9, color: INK.muted,
              transform: f === 0 ? 'none' : f === 1 ? 'translateX(-100%)' : 'translateX(-50%)' }}>
              {fmtMsFine(scale * f)}
            </div>
          ))}
        </div>
        <div />
      </div>
    </div>
  )
}

const Caption = ({ children }) => <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{children}</div>

export default function TraceTiming({ timing, timingSince, steps, labels }) {
  const data = useMemo(() => timingRows(timing, steps, labels), [timing, steps, labels])
  const { rows, scale, timed, notes } = data
  const phases = rows.filter((r) => !r.indent)
  const parts = rows.filter((r) => r.indent)
  const pre = phases.find((r) => r.key === 'cc_pre')
  // The components are milliseconds next to seconds upstream: they get their own axis, 0..CC pre-processing.
  const partScale = pre ? Math.max(pre.ms, ...parts.map((r) => r.start + r.ms)) : Math.max(0, ...parts.map((r) => r.start + r.ms))

  if (!rows.length) {
    return (
      <div className="text-[11px] font-mono text-gray-500">
        Timing: not recorded for this request{timingSince ? ` (timing recorded from ${fmtDate(timingSince)})` : ''}; no component durations either.
      </div>
    )
  }
  return (
    <div className="space-y-2" role="group" aria-label="Request timing">
      <div className="flex items-baseline justify-between gap-2 flex-wrap">
        <div className="text-[10px] font-mono text-gray-500">
          <span className="uppercase tracking-wider">Timing</span>
          {timed && data.total !== null ? <span className="text-gray-300"> · {fmtMsFine(data.total)} total</span> : null}
        </div>
        {timed ? (
          <div className="text-[10px] font-mono text-gray-600">from arrival at the proxy to the response finished</div>
        ) : (
          <div className="text-[10px] font-mono text-amber-200/80">
            {timingSince ? `Timing recorded from ${fmtDate(timingSince)}; this request predates it.` : 'Request timing not recorded for this request.'}
            {' '}Showing the components' own durations only.
          </div>
        )}
      </div>
      {phases.length ? <Waterfall rows={phases} scale={scale} label="Request phases" /> : null}
      {parts.length ? (
        <div className="space-y-1">
          {timed ? <Caption>AQ pre-processing breakdown · axis 0 to {fmtMsFine(partScale)} · laid end to end in pipeline order (sequential, not actual start times)</Caption>
            : <Caption>Component durations · laid end to end in pipeline order (sequential, not actual start times)</Caption>}
          <Waterfall rows={parts} scale={partScale} label="AQ pre-processing by component" sequential />
        </div>
      ) : null}
      {notes.map((n) => <div key={n} className="text-[10px] font-mono text-gray-500">{n}</div>)}
    </div>
  )
}

/* Window mode: p50 / p95 of AQ pre-processing, wait for first byte and total (requests sent upstream) over the window's timed requests. */
export function WindowTiming({ timing, total }) {
  const rows = windowTimingRows(timing)
  if (!rows.length) {
    return <div className="text-[10px] font-mono text-gray-600">Request timing: none recorded in this window.</div>
  }
  return (
    <div className="flex flex-wrap items-start gap-x-6 gap-y-2" aria-label="Request timing percentiles">
      {rows.map((r) => (
        <div key={r.key}>
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono flex items-center gap-1.5">
            <span style={{ display: 'inline-block', width: 8, height: 8, borderRadius: 2, background: r.color }} />{r.label}
          </div>
          <div className="text-sm font-mono text-gray-200">
            p50 {fmtMsFine(r.p50)} <span className="text-gray-500">· p95 {fmtMsFine(r.p95)}</span>
          </div>
        </div>
      ))}
      <div className="text-[10px] font-mono text-gray-600 self-end">
        over {Number(timing.requests)} timed request{Number(timing.requests) === 1 ? '' : 's'}
        {Number(total) > Number(timing.requests)
          ? ` · ${Number(total) - Number(timing.requests)} without timing${timing.since ? ` (timing recorded from ${fmtDate(timing.since)})` : ''}` : ''}
      </div>
    </div>
  )
}
