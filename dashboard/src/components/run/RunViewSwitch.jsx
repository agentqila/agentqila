import React from 'react'

/* The view switch of a merged run tab (Turns: Events | Table, Trace: Requests | Spans, Agents: List | Graph): a fixed set, so a
   segmented control, never typing. Props: views [[id, label]], view (open id), onChange(id), label (the group's accessible name). */
export default function RunViewSwitch({ views, view, onChange, label }) {
  return (
    <div className="flex items-center gap-2" data-testid="run-view-switch">
      <span className="cc-text-label font-mono text-gray-500">View</span>
      <div className="inline-flex rounded border border-white/10 overflow-hidden" role="group" aria-label={label}>
        {views.map(([id, name]) => (
          <button key={id} type="button" aria-pressed={view === id} data-testid={`run-view-${id}`} onClick={() => onChange(id)}
            className={`px-3 py-1 cc-text-label font-mono ${view === id ? 'bg-white/10 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{name}</button>
        ))}
      </div>
    </div>
  )
}
