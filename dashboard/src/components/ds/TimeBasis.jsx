import React from 'react'

// One duration cell (from ds/thinkingTime timeCell). Not interactive: estimates carry a dotted underline next to the
// visible "est." word (so meaning is never colour or underline alone), and screen readers get one short phrase.
export default function TimeBasis({ cell, hint }) {
  const c = cell || { text: '—', sr: 'not available', estimated: false }
  return (
    <span className="whitespace-nowrap">
      <span aria-hidden="true" className={c.estimated ? 'underline decoration-dotted underline-offset-2' : ''}>{c.text}</span>
      <span className="sr-only">{c.sr}</span>
      {hint && <span className="block text-[10px] text-gray-400">{hint}</span>}
    </span>
  )
}

// The one help control for a group of timing columns: a visible "?" button in the header cell that toggles an
// inline block (TimeBasisHelpPanel) above the table. No popover, no absolute positioning; a native button is
// keyboard operable, and the click is stopped so it never reaches sort or row handlers.
export function TimeBasisHelp({ open, onToggle, controls, label = 'How these times are worked out' }) {
  return (
    <button type="button" aria-expanded={!!open} aria-controls={controls}
      onClick={e => { e.stopPropagation(); onToggle() }}
      className="ml-1 rounded border border-white/20 px-1 leading-none text-gray-400 hover:text-gray-200 focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400">
      <span aria-hidden="true">?</span><span className="sr-only">{label}</span>
    </button>
  )
}

export function TimeBasisHelpPanel({ id, open, text }) {
  return (
    <div id={id} hidden={!open} className="sticky left-0 mb-2 max-w-prose rounded border border-white/10 bg-black/30 p-2 text-[11px] text-gray-300 whitespace-normal">
      {text}
    </div>
  )
}
