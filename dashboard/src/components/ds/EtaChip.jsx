import React from 'react'
import InfoTip from './InfoTip'
import NoData from './NoData'
import { etaModel, ETA_TIP } from '../../ds/eta'
import { noDataText } from '../../ds/capture/registry'

const TONE = {
  ok: 'bg-cyan-500/10 text-cyan-200 border-cyan-400/30',
  warn: 'bg-amber-500/10 text-amber-200 border-amber-400/30',
  muted: 'bg-white/5 text-gray-400 border-white/10',
}

/* The run ETA, one component for every place it shows (Run header, Runs list, Overview, sub-agent rows).
   Props: est (one estimate from /api/runs/{id}/eta or /api/eta/live), variant ('chip' one line, for rows;
   'line' chip plus the full sentence, basis, track record and the capture note, for the Run header), className.
   Renders nothing for a run with no estimate or one silent so long it is not live. */
export default function EtaChip({ est, variant = 'chip', className = '' }) {
  const m = etaModel(est)
  if (!m) return null
  const why = m.noData ? noDataText(m.noData) : null
  const chip = (
    <span className={`inline-flex items-center gap-1 px-1.5 rounded border text-[11px] font-mono whitespace-nowrap ${TONE[m.tone]}`}
      data-testid="eta-chip" data-state={m.state} title={m.detail}>
      {m.label}
      <InfoTip label="About this estimate" testid="eta-tip">{ETA_TIP}</InfoTip>
    </span>
  )
  if (variant !== 'line') return <span className={className}>{chip}</span>
  return (
    <div className={`space-y-1 ${className}`} data-testid="eta-line">
      <div className="flex flex-wrap items-center gap-2">
        {chip}
        {m.confidence ? <span className="text-[10px] font-mono text-gray-500" data-testid="eta-confidence">{m.confidence}</span> : null}
      </div>
      <div className="text-[11px] font-mono text-gray-400" data-testid="eta-detail">{m.detail}</div>
      {m.record ? <div className="text-[11px] font-mono text-gray-500" data-testid="eta-record">{m.record}</div> : null}
      {m.noData && why ? <NoData id={m.noData} className="mt-1" /> : null}
    </div>
  )
}
