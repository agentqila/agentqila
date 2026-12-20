import React from 'react'
import { stateInfo } from '../../ds/status'

/* A small word for how far a figure can be trusted: Measured, Estimated, Partial, Stale, Unavailable, Not permitted
   (ds/status.js). Props: state; name (what it is about, for screen readers); detail (short text after the word); title.
   The word is the signal; colour only supports it. */
export default function DataState({ state, name, detail, title, className = '' }) {
  const s = stateInfo(state)
  return (
    <span data-testid="data-state" data-state={s.id} title={title || s.aria}
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[10px] font-mono ${s.cls} ${className}`}>
      <span className="sr-only">{name ? `${name}: ` : ''}</span>{s.label}{detail ? <span className="text-gray-500"> · {detail}</span> : null}
    </span>
  )
}
