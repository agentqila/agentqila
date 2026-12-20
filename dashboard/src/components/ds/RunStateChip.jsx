import React from 'react'
import { runStateModel } from '../../ds/runState'

const TONE = {
  ok: 'bg-cyan-500/10 text-cyan-200 border-cyan-400/30',
  warn: 'bg-amber-500/10 text-amber-200 border-amber-400/30',
  bad: 'bg-red-500/10 text-red-200 border-red-400/30',
  muted: 'bg-white/5 text-gray-300 border-white/10',
}

/* One run's state from /api/runs/ops (cc-runstate): the chip, its basis (observed / inferred) and, with
   variant="line", the evidence line (time in state, cause, threshold, missing telemetry). Unknown stays unknown. */
export default function RunStateChip({ row, variant = 'chip' }) {
  const m = runStateModel(row)
  if (!m) return null
  const chip = (
    <span className={`inline-flex items-center gap-1 px-1.5 rounded border text-xs font-mono whitespace-nowrap ${TONE[m.tone] || TONE.muted}`}
      data-testid="run-state-chip" data-state={row.state} title={m.detail}>
      {m.label}<span className="text-gray-400">· {m.basis}</span>
    </span>
  )
  if (variant !== 'line') return chip
  return (
    <span className="inline-flex flex-wrap items-baseline gap-2">
      {chip}<span className="text-xs font-mono text-gray-400" data-testid="run-state-detail">{m.detail}</span>
    </span>
  )
}
