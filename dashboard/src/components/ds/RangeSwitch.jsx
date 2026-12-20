import React from 'react'
import { RANGES } from '../../ds/trend'

/* 24h / 7d / 30d switch. Props: value ('24h'|'7d'|'30d'); onChange(id); ids (optional): offer only these ranges. */
export default function RangeSwitch({ value, onChange, ids }) {
  return (
    <div className="flex gap-1" role="group" aria-label="Time range">
      {RANGES.filter(r => !ids || ids.includes(r.id)).map(r => (
        <button key={r.id} onClick={() => onChange(r.id)} aria-pressed={value === r.id}
          className={`px-2 py-1 text-xs font-mono rounded ${value === r.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{r.label}</button>
      ))}
    </div>
  )
}
