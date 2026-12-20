import React from 'react'
import { childRows, fmtChildCost } from '../../ds/levelChildren'

/* The child table of a department or org roll-up (D5): one row per workspace of the set, which adds up to the figures
   above it. Nothing is drawn for a one-workspace answer (the server sends no `children` there). Costs are the same priced
   spend as the page's totals. */
export default function LevelChildren({ data }) {
  const { rows, total } = childRows(data)
  if (!rows.length) return null
  return (
    <section aria-label="Workspaces in this view" data-testid="level-children" className="glass-card p-3 space-y-2">
      <h2 className="text-sm font-bold text-white">Workspaces in this view</h2>
      <table className="w-full text-xs">
        <caption className="sr-only">Runs, requests and spend per workspace; they add up to the totals on this page.</caption>
        <thead><tr className="text-left text-gray-400"><th scope="col">Workspace</th><th scope="col" className="text-right">Runs</th><th scope="col" className="text-right">Requests</th><th scope="col" className="text-right">Spend</th></tr></thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.workspace} className="border-t border-white/5" data-testid={`level-child-${r.workspace}`}>
              <th scope="row" className="text-left font-normal text-gray-200 truncate" title={r.workspace}>{r.name}</th>
              <td className="text-right font-mono">{r.runs.toLocaleString()}</td>
              <td className="text-right font-mono">{r.requests.toLocaleString()}</td>
              <td className="text-right font-mono">{fmtChildCost(r.cost)}</td>
            </tr>
          ))}
        </tbody>
        <tfoot><tr className="border-t border-white/20 text-gray-100" data-testid="level-children-total">
          <th scope="row" className="text-left font-normal">All {rows.length} workspace{rows.length === 1 ? '' : 's'}</th>
          <td className="text-right font-mono">{total.runs.toLocaleString()}</td><td className="text-right font-mono">{total.requests.toLocaleString()}</td>
          <td className="text-right font-mono">{fmtChildCost(total.cost)}</td></tr></tfoot>
      </table>
    </section>
  )
}
