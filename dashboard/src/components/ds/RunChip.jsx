import React from 'react'
import { Link } from 'react-router-dom'
import { runChipModel } from '../../ds/runChip'

/* A chip linking to the run a detection or incident was tagged with. No run id: nothing is drawn (the caller may show its own empty text). */
export default function RunChip({ runId, className = '' }) {
  const m = runChipModel(runId)
  if (!m) return null
  return (
    <Link to={m.to} title={m.id} aria-label={m.label} data-testid="run-chip"
      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full border border-cyan-500/30 bg-cyan-500/10 text-cyan-300 cc-text-label font-mono hover:bg-cyan-500/20 focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-300 ${className}`}>
      <span aria-hidden="true">Run</span> {m.short}
    </Link>
  )
}
