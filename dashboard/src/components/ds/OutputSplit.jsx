import DataTable from './DataTable'
import InfoTip from './InfoTip'
import { money } from '../../ds/cost'
import { hasSplitData, splitBar, splitNote, splitRows, tokenCount } from '../../ds/outputSplit'

// Output spend split into thinking / acting / answering: a stacked bar, a legend and an honest note, then by-model
// and by-harness tables. Every figure is the server's (output_split of the account cost API); Claude figures are estimates.
const TONE = { thinking: 'bg-violet-400', acting: 'bg-cyan-400', answering: 'bg-emerald-400' }

export function SplitBar({ split, testid = 'output-split-bar' }) {
  const bar = splitBar(split)
  const note = splitNote(split)
  if (!bar.length) {
    return <div className="text-[11px] text-gray-500 font-mono" data-testid={testid}>
      No thinking / acting split recorded in this window.{note ? ` ${note}` : ''}</div>
  }
  return (
    <div className="space-y-2" data-testid={testid}>
      <div className="flex h-2.5 w-full rounded overflow-hidden bg-white/10" role="img"
        aria-label={bar.map(b => `${b.label} ${b.pct}%`).join(', ')}>
        {bar.map(b => b.pct > 0 && <span key={b.key} className={TONE[b.key]} style={{ width: `${b.pct}%` }} />)}
      </div>
      <ul className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] font-mono text-gray-300">
        {bar.map(b => (
          <li key={b.key} className="flex items-center gap-1.5">
            <span className={`inline-block h-2 w-2 rounded-sm ${TONE[b.key]}`} aria-hidden="true" />
            {b.label} {b.pct}% · {money(b.usd)} · {tokenCount(b.tokens)} tokens
          </li>
        ))}
      </ul>
      {note && <div className="text-[10px] text-gray-500 font-mono">{note}</div>}
    </div>
  )
}

const pct = v => (v === null ? '—' : `${v}%`)

function SplitTable({ testid, title, list, kind, nameLabel }) {
  const rows = splitRows(list, kind)
  if (!rows.length) return null
  const columns = [
    { key: 'name', label: nameLabel, sortable: true },
    { key: 'thinkingPct', label: 'Thinking', align: 'right', sortable: true, render: r => `${pct(r.thinkingPct)} · ${money(r.thinkingUsd)}` },
    { key: 'actingPct', label: 'Acting', align: 'right', sortable: true, render: r => `${pct(r.actingPct)} · ${money(r.actingUsd)}` },
    { key: 'answeringPct', label: 'Answering', align: 'right', sortable: true, render: r => `${pct(r.answeringPct)} · ${money(r.answeringUsd)}` },
    { key: 'note', label: 'Note', render: r => <span className="text-gray-500">{r.note}</span> },
  ]
  return (
    <div className="space-y-1">
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{title}</div>
      <DataTable testid={testid} columns={columns} rows={rows} rowKey="key" pageSize={10} />
    </div>
  )
}

export default function OutputSplitPanel({ totals }) {
  if (!hasSplitData(totals)) return null
  const t = totals
  return (
    <div className="glass-card p-4 space-y-3" data-testid="tile-output-split">
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Output spend: thinking vs acting</div>
      <SplitBar split={t.output_split} />
      <SplitTable testid="split-by-model" title="By model" list={t.by_model} kind="model" nameLabel="Model" />
      <SplitTable testid="split-by-harness" title="By harness" list={t.by_harness} kind="harness" nameLabel="Harness" />
      <div className="text-[10px] text-gray-600 font-mono">Dollar figures are estimates. <InfoTip label="About the output split">Shares are of output tokens; dollar figures are estimates priced from the same table as spend.</InfoTip></div>
    </div>
  )
}
