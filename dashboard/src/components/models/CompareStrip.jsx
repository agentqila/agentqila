import React from 'react'
import StatTile from '../ds/StatTile'
import { colorOf, modelName, comparePrompt, MIN_COMPARE } from '../../ds/modelAnalytics'

// The comparison strip: 2 to 4 models picked in the table, one tile per measure (the Overview's StatTile slots, equal heights).
// The best value of a measure is named in words, never marked by colour alone.
export default function CompareStrip({ metrics, selected, colors, onClear }) {
  if (selected.length < MIN_COMPARE) {
    return <p className="text-[11px] font-mono text-gray-500" data-testid="compare-prompt">{comparePrompt(selected.length)}</p>
  }
  return (
    <div className="space-y-2" data-testid="compare-strip">
      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4 items-stretch">
        {metrics.map((m) => (
          <StatTile key={m.id} testid={`compare-${m.id}`} label={m.label} value={<span className="text-sm text-gray-300">{m.better}</span>} sub={m.note}
            breakdown={m.values.map((v) => ({
              label: modelName(v.model), value: v.text,
              node: (
                <span className="inline-flex items-center gap-1.5">
                  <span aria-hidden="true" className="inline-block w-2 h-2 rounded-sm" style={{ background: colorOf(colors, v.model) }} />
                  <span>{v.text}</span>{v.best ? <span className="text-emerald-300"> best</span> : null}
                </span>
              ),
            }))} />
        ))}
      </div>
      <button type="button" onClick={onClear} className="text-[11px] font-mono text-cyan-300 hover:underline">Clear the comparison</button>
    </div>
  )
}
