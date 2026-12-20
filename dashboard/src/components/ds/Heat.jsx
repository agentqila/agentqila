import React from 'react'
import { HEAT_LEVELS, heatLevel, heatStyle } from '../../ds/heat'

/* One heat cell. Props: value (number), max (number); label (string, tooltip/aria: what the cell is); children
   (overrides the shown text; default is the 0-4 level digit, so colour is never the only signal). */
export function HeatCell({ value, max, label = '', children }) {
  const lvl = heatLevel(value, max)
  const s = heatStyle(lvl)
  return (
    <span className="inline-flex items-center justify-center min-w-[1.75rem] h-6 rounded text-[11px] font-mono" data-level={lvl}
      style={{ background: s.bg, color: s.fg }} title={`${label ? `${label}: ` : ''}level ${lvl} (${s.label})`} aria-label={`${label ? `${label}, ` : ''}level ${lvl} of 4, ${s.label}`}>
      {children !== undefined ? children : lvl}
    </span>
  )
}

/* Legend for the five levels (digit + word + swatch). No props. */
export function HeatLegend() {
  return (
    <div className="flex flex-wrap items-center gap-3 text-[10px] font-mono text-gray-500" aria-label="Heat legend">
      {HEAT_LEVELS.map(l => (
        <span key={l.level} className="inline-flex items-center gap-1">
          <span className="inline-flex w-5 h-5 items-center justify-center rounded" style={{ background: l.bg, color: l.fg }}>{l.level}</span>{l.label}
        </span>
      ))}
    </div>
  )
}
