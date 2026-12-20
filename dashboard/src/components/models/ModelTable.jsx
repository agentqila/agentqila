import React from 'react'
import { COLUMNS, ariaSort, colorOf, modelName } from '../../ds/modelAnalytics'

// The sortable model table of Cost > By model. Sorting, filtering and the cell wording are ds/modelAnalytics.js; this draws them.
// The header buttons sort (aria-sort on the th); the checkbox picks a model for the comparison strip; the model name opens its
// detail. Estimated and unpriced figures say so in words, not colour alone.

const Basis = ({ cell }) => (cell.basis ? <span className={`block text-[9px] ${cell.basis === 'measured' ? 'text-gray-500' : 'text-amber-400'}`}>{cell.basis === 'measured' ? 'measured' : 'est.'}</span> : null)

export default function ModelTable({ rows, sort, onSort, compare, onCompare, open, onOpen, colors, compareFull }) {
  return (
    <div className="overflow-x-auto" data-testid="model-table-wrap">
      <table className="w-full min-w-[1500px] text-[11px] font-mono tabular-nums" data-testid="model-table" aria-label="Models in this window, one row each">
        <thead className="text-gray-500">
          <tr>
            <th scope="col" className="text-left font-normal w-8"><span className="sr-only">Compare</span></th>
            {COLUMNS.map((c) => (
              <th key={c.id} scope="col" aria-sort={ariaSort(sort, c.id)} className={`font-normal px-1 py-1 ${c.align === 'left' ? 'text-left' : 'text-right'} ${c.id === 'model' ? 'sticky left-0 bg-[var(--mv-surface)]' : ''}`} title={c.hint || undefined}>
                <button type="button" onClick={() => onSort(c.id)} className="hover:text-gray-200 whitespace-nowrap" data-testid={`sort-${c.id}`}>
                  {c.label}{sort.key === c.id ? <span aria-hidden="true"> {sort.dir === 'asc' ? '▲' : '▼'}</span> : null}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const picked = compare.includes(r.model)
            const on = open === r.model
            return (
              <tr key={r.key} className={`text-gray-300 border-t border-white/5 ${on ? 'bg-cyan-500/5' : ''}`} data-testid="model-row" aria-selected={on || undefined}>
                <td className="py-1">
                  <input type="checkbox" checked={picked} disabled={!picked && compareFull} onChange={() => onCompare(r.model)} aria-label={`Compare ${modelName(r.model)}`} className="accent-cyan-400" />
                </td>
                <td className="px-1 text-left text-gray-400" title={r.providerText}>{r.providerText}</td>
                <td className={`px-1 text-left sticky left-0 bg-[var(--mv-surface)] ${on ? 'text-cyan-200' : 'text-gray-100'}`}>
                  <button type="button" onClick={() => onOpen(on ? '' : r.model)} aria-pressed={on} className="flex items-center gap-1.5 hover:underline text-left" title={`Open the detail of ${modelName(r.model)}`}>
                    <span aria-hidden="true" className="inline-block w-2.5 h-2.5 rounded-sm shrink-0" style={{ background: colorOf(colors, r.model) }} />
                    <span className="break-all">{r.name}</span>
                  </button>
                </td>
                <td className="px-1 text-right whitespace-nowrap">{r.calls}<span className="block text-[9px] text-gray-500">{r.share}</span></td>
                <td className={`px-1 text-right whitespace-nowrap ${r.spend.flag === 'unpriced' || r.spend.flag === 'partly' ? 'text-amber-400' : ''}`} title={r.spend.title || undefined}>
                  {r.spend.text}
                  {r.spend.flag === 'unpriced' ? <span role="img" aria-label="unpriced model"> ⚑</span> : null}
                  {r.spend.note ? <span className="block text-[9px] text-amber-400">{r.spend.note}</span> : <span className="block text-[9px] text-gray-500">{r.unpriced ? '' : `${r.spendShare} of spend`}</span>}
                </td>
                <td className="px-1 text-right">{r.inTok}</td>
                <td className="px-1 text-right">{r.outTok}</td>
                <td className="px-1 text-right">{r.crTok}</td>
                <td className="px-1 text-right">{r.cwTok}</td>
                <td className="px-1 text-right">{r.hit}</td>
                <td className="px-1 text-right">{r.saved}</td>
                <td className="px-1 text-right">{r.avgMs}</td>
                <td className="px-1 text-right" title={r.p95Title || undefined}>{r.p95}{r.p95Title ? <span className="block text-[9px] text-gray-500">n &lt; 20</span> : null}</td>
                <td className="px-1 text-right" title={r.ttft.title}>{r.ttft.text}<Basis cell={r.ttft} /></td>
                <td className="px-1 text-right" title={r.speed.title}>{r.speed.text}<Basis cell={r.speed} /></td>
                <td className="px-1 text-right">{r.thinking}</td>
                <td className="px-1 text-right">{r.tool}</td>
                <td className="px-1 text-right" title={r.failure.title}>{r.failure.text}</td>
                <td className="px-1 text-right" title={r.clientNames || undefined}>{r.clients}</td>
                <td className="px-1 text-right">{r.runs}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
