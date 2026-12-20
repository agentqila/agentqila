import React from 'react'

// Parity with the reference implementation of a metric: text only, never a number. "measured" shows the reference text the
// run record was filed under; anything else (including a catalog that predates the field) reads "unmeasured".
export default function ParityBadge({ metric }) {
  const measured = metric?.parity_status === 'measured'
  const ref = measured && typeof metric.parity_ref === 'string' && metric.parity_ref ? ` (${metric.parity_ref})` : ''
  return <span data-testid="parity-badge" className="text-xs text-gray-400 border border-white/20 rounded px-1">Parity: {measured ? 'measured' : 'unmeasured'}{ref}</span>
}
