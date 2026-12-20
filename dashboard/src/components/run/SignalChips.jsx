import React from 'react'
import { Link } from 'react-router-dom'
import { SIGNALS, TONE_CLASS, chipHref, chipView } from '../../ds/runSignals'

/* The six signal chips of one timeline row: shape + number, never colour alone; n/a when there is no data. The hover is the
   server's one-line definition and which number this is. Each chip opens the existing detail page for the node. */
export default function SignalChips({ node, definitions, runId, kind, turn }) {
  if (!node || !node.signals) return null
  return (
    <span className="shrink-0 inline-flex items-center gap-1" data-testid="signal-chips">
      {SIGNALS.map(([name]) => {
        const v = chipView(name, node.signals[name], definitions)
        return (
          <Link key={name} to={chipHref(name, runId, kind, turn)} title={v.title} aria-label={v.aria} data-testid={`chip-${name}`}
            className="inline-flex items-center gap-0.5 px-1 rounded border border-gray-400/30 cc-text-label leading-4 hover:bg-white/10">
            <span aria-hidden="true" className={TONE_CLASS[v.tone]}>{v.glyph}</span>
            <span className={v.noData ? 'text-gray-500' : 'text-gray-200'}>{v.text}</span>
          </Link>
        )
      })}
    </span>
  )
}
