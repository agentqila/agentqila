import React, { useState } from 'react'
import InfoTip from '../ds/InfoTip'
import { fmtWhen, fmtUsd } from '../../runsShared'

/* One group of repeated guard events of the same kind: count, average / total cost, occurrence timeline, the latest
   occurrences. The original message stays under 'What can I do?'; 'Show all' lists every occurrence ungrouped.
   Lives in the Safety tab; the Guard strip on top shows only a one-line summary of the top group. */
export default function WarningGroup({ g }) {
  const [help, setHelp] = useState(false)
  const [all, setAll] = useState(false)
  const block = g.action === 'block'
  const peak = Math.max(1, ...g.bins)
  const hasTokens = g.latest.some((r) => r.tokens != null)
  return (
    <div className="w-full rounded-lg border border-white/10 p-3 space-y-2 font-sans text-xs" data-testid={`guard-group-${g.key}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${block ? 'bg-red-500/20 text-red-300' : 'bg-amber-500/20 text-amber-300'}`}>{block ? 'Block' : 'Warn'}</span>
        <span className="text-sm font-semibold text-white">{g.title}</span>
        <span className="text-gray-400">x{g.count}</span>
        <span className="ml-auto text-gray-500">last: {fmtWhen(g.last)}</span>
      </div>
      {g.count > 1 ? (
        <div className="flex flex-wrap gap-6">
          <div><div className="text-gray-500">{g.predicted ? 'Predicted cost each' : g.peak ? 'Spend at the first warning' : 'Average cost'}</div><div className="text-sm font-semibold text-gray-100">{g.predicted ? '≈ ' : ''}{fmtUsd(g.peak ? Math.min(...g.all.map((e) => Number(e.usd) || 0)) : g.avgUsd)}</div></div>
          <div><div className="text-gray-500">{g.predicted ? 'Predicted re-cache cost, all (not a bill)' : g.peak ? 'Peak (highest spend reached)' : 'Total'}</div><div className={`text-sm font-semibold ${block ? 'text-red-300' : 'text-amber-300'}`}>{g.predicted ? '≈ ' : ''}{fmtUsd(g.totalUsd)}</div></div>
        </div>
      ) : null}
      {g.predicted ? <div className="text-gray-500" data-testid="predicted-note">Predicted before the response was sent. <InfoTip label="About predicted warnings">The cache may still have been hit; the actual cache result per warning is not shown here.</InfoTip></div> : null}
      {g.bins.length > 1 && g.count > 1 ? (
        <div className="flex items-end gap-px h-10 border-b border-white/10" role="img" aria-label={`${g.count} occurrences over time, oldest to newest`}>
          {g.bins.map((n, i) => <span key={i} className="flex-1 rounded-t-sm" style={{ height: `${n ? Math.max(8, (n / peak) * 100) : 0}%`, background: '#d9a400', opacity: 0.85 }} />)}
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" aria-expanded={help} onClick={() => setHelp((v) => !v)} className="px-2 py-0.5 rounded border border-white/10 text-gray-300 hover:text-white">What can I do?</button>
        {g.count > g.latest.length ? (
          <button type="button" aria-expanded={all} onClick={() => setAll((v) => !v)} className="text-cyan-300 hover:text-cyan-200">{all ? 'Hide the full list' : `Show all ${g.count} occurrences`}</button>
        ) : null}
      </div>
      {help ? <div className="rounded-md bg-white/5 p-2 text-gray-300 leading-relaxed">{g.message}</div> : null}
      <table className="w-full text-left">
        <caption className="text-left text-gray-500 pb-1">Latest occurrences</caption>
        <thead><tr className="text-gray-500"><th className="font-normal py-0.5">When</th>{hasTokens ? <th className="font-normal py-0.5 text-right">{g.predicted ? 'Predicted tokens re-cached' : 'Tokens re-cached'}</th> : null}<th className="font-normal py-0.5 text-right">{g.predicted ? 'Predicted cost' : 'Cost'}</th></tr></thead>
        <tbody>
          {g.latest.map((r, i) => (
            <tr key={i} className="border-t border-white/5 text-gray-300">
              <td className="py-1">{fmtWhen(r.created_at)}</td>
              {hasTokens ? <td className="py-1 text-right tabular-nums">{r.tokens == null ? '-' : r.tokens.toLocaleString()}</td> : null}
              <td className="py-1 text-right tabular-nums text-gray-100">{g.predicted ? '≈ ' : ''}{fmtUsd(r.usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {all ? (
        <ul className="text-gray-400 space-y-0.5 font-mono text-[11px]">
          {g.all.map((e, i) => <li key={i} className={e.action === 'block' ? 'text-red-300' : ''}>{fmtWhen(e.created_at)} · {e.action === 'block' ? 'block' : 'warn'} · {String(e.message).replace(/^AgentQila guard: /, '')}</li>)}
        </ul>
      ) : null}
    </div>
  )
}
