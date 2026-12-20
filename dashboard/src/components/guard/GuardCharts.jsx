import React, { useId, useState } from 'react'
import InfoTip from '../ds/InfoTip'
import { isLong, VISIBLE_HINT_WORDS } from '../../ds/verbosity'
import { Link } from 'react-router-dom'
import { ResponsiveContainer, ComposedChart, Bar, Line, XAxis, YAxis, CartesianGrid, Tooltip } from 'recharts'
import { fetchJson } from '../../runsShared'
import useLoad from '../ds/useLoad'
import Collapsible from '../ds/Collapsible'
import RangeSwitch from '../ds/RangeSwitch'
import StatTile from '../ds/StatTile'
import ClientFilter from '../ClientFilter'
import useClientSelection from '../useClientSelection'
import {
  loopsLoad, CHART_TEXT, RANGE_WORDS, UNIT_WORDS, SERIES, slotVar, guardSeriesUrl, seriesOf, chartRows, chartState, summaryText, tableModel,
  delta, ruleBars, clientBars, toolBars, barTable, barSummary, healthTiles,
} from '../../ds/guardCharts'

/* The Safety graphs. Every chart is a card of the same structure (question as the title, what the counts are, a legend, the chart
   or its table, the change against the window before) fed by GET /api/guard/series. A chart never draws a flat zero line for
   a read that failed or a window with nothing in it: it says which, and why. `<ChartFrame>` owns that; the chart bodies below
   only draw. Colours are the --gv-* tokens (styles/globals.css), one palette slot per category, the same in every chart. */

const DAYS = { '24h': 1, '7d': 7, '30d': 30 }
const AXIS = { fontSize: 10, fill: 'var(--gv-muted)' }

/** The page's range, client selection and one read per kind of series (they share one filter row above the charts). */
export function useGuardGraphs(initialRange = '7d') {
  const [range, setRange] = useState(initialRange)
  const sel = useClientSelection(DAYS[range] || 7)
  return { range, setRange, sel, filtered: sel.selected.length > 0 }
}

/** One read of a kind of series; `data` keeps the last answer while the same read refreshes (useLoad). */
export function useSeries(kind, range, clientsQ) {
  const [load] = useLoad(() => fetchJson(guardSeriesUrl(kind, range, clientsQ)), [kind, range, clientsQ])
  return load
}

const Swatch = ({ color, dashed }) => (dashed
  ? <span className="gv-swatch inline-block w-4 border-t-2 border-dashed align-middle" style={{ borderColor: color }} aria-hidden="true" />
  : <span className="gv-swatch inline-block w-2.5 h-2.5 rounded-sm align-middle" style={{ background: color }} aria-hidden="true" />)

function Legend({ items }) {
  if (items.length < 2) return null
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] font-mono text-gray-300 mb-2" aria-label="Legend" data-testid="gv-legend">
      {items.map(s => (
        <li key={s.id} className="flex items-center gap-1.5" title={s.note || undefined}>
          <Swatch color={s.color} dashed={s.dashed} /><span>{s.label}</span>{s.total !== undefined ? <span className="text-gray-500 tabular-nums">{s.total}</span> : null}
        </li>
      ))}
    </ul>
  )
}

function DataTable({ model, caption }) {
  return (
    <div className="overflow-x-auto" data-testid="gv-table">
      <table className="w-full text-[11px] font-mono">
        <caption className="sr-only">{caption}</caption>
        <thead><tr>{model.columns.map(c => <th key={c} scope="col" className="pb-1 pr-3 font-normal text-left text-[10px] uppercase text-gray-500 whitespace-nowrap">{c}</th>)}</tr></thead>
        <tbody>{model.rows.map((r, i) => (
          <tr key={i} className="border-t border-white/5 text-gray-300">{r.map((c, j) => (j === 0 ? <th key={j} scope="row" className="py-0.5 pr-3 font-normal text-left whitespace-nowrap text-gray-200">{c}</th> : <td key={j} className="pr-3 tabular-nums">{c}</td>))}</tr>
        ))}</tbody>
      </table>
    </div>
  )
}

/* The frame of one chart. `state` is ds/guardCharts chartState(); `table` the same numbers as rows; `children` the chart. */
export function ChartFrame({ testid, chart, state, summary, table, legend, footer, children }) {
  const [asTable, setAsTable] = useState(false)
  const id = useId()
  const text = CHART_TEXT[chart] || { title: chart, what: '' }
  const ready = state.kind === 'ready'
  return (
    <section className="glass-card gv-root p-4 flex flex-col min-w-0 h-full" data-testid={testid} data-state={state.kind} aria-labelledby={`${id}-t`}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h4 id={`${id}-t`} className="text-sm font-bold text-white">{text.title}</h4>
          <p className="text-[10px] font-mono text-gray-500 mt-0.5 break-words">{text.what}</p>
        </div>
        {ready ? (
          <button type="button" aria-pressed={asTable} aria-controls={`${id}-b`} onClick={() => setAsTable(v => !v)} data-testid="gv-table-toggle"
            className={`shrink-0 px-2 py-1 rounded border text-[11px] font-mono ${asTable ? 'border-cyan-400 text-cyan-200 bg-cyan-500/10' : 'border-white/10 text-gray-400 hover:text-white'}`}>Show as table</button>
        ) : null}
      </div>
      <div id={`${id}-b`} className="flex-1 min-h-[14rem] mt-3 flex flex-col">
        {state.kind === 'loading' ? <div className="m-auto text-xs font-mono text-cyan-400 animate-pulse" data-testid="gv-loading">Loading…</div> : null}
        {state.kind === 'error' ? <div className="m-auto text-xs font-mono text-red-400 text-center" role="alert" data-testid="gv-error">{`Could not load: ${state.reason}`}</div> : null}
        {state.kind === 'unavailable' ? <div className="m-auto text-xs font-mono text-amber-300 text-center" role="status" data-testid="gv-unavailable">{`Unavailable: ${state.reason}`}</div> : null}
        {state.kind === 'empty' ? (
          <div className="m-auto text-center font-mono" data-testid="gv-empty">
            <div className="text-lg text-gray-500" aria-hidden="true">—</div>
            <div className="text-xs text-gray-300">No data in this window</div>
            <div className="text-[11px] text-gray-500 mt-1 max-w-sm">{state.reason}</div>
          </div>
        ) : null}
        {ready && asTable ? <DataTable model={table} caption={`${text.title} (table of the chart's numbers)`} /> : null}
        {ready && !asTable ? <div role="group" aria-label={summary} className="flex-1 flex flex-col">{legend}{children}</div> : null}
      </div>
      {ready && !asTable && footer ? <div className="text-[10px] font-mono text-gray-500 mt-2" data-testid="gv-footer">{footer}</div> : null}
    </section>
  )
}

/* Tooltip: the value leads, the name follows; every series at that time, then the total and the same time one window before. */
function SeriesTooltip({ active, payload, kind }) {
  if (!active || !payload || !payload.length) return null
  const row = payload[0].payload
  const defs = SERIES[kind] || []
  return (
    <div className="rounded border border-white/10 px-2 py-1.5 text-[11px] font-mono" style={{ background: 'var(--gv-surface)', color: 'var(--gv-ink)' }} data-testid="gv-tooltip">
      <div className="text-gray-400 mb-1">{row.title}</div>
      {defs.filter(s => row[s.id] > 0).map(s => (
        <div key={s.id} className="flex items-center gap-2"><Swatch color={slotVar(s.slot)} /><b className="tabular-nums">{row[s.id]}</b><span style={{ color: 'var(--gv-ink2)' }}>{s.label}</span></div>
      ))}
      <div className="mt-1 border-t border-white/10 pt-1 flex items-center gap-2"><b className="tabular-nums">{row.total}</b><span style={{ color: 'var(--gv-ink2)' }}>total</span></div>
      <div className="flex items-center gap-2"><b className="tabular-nums">{row.previous}</b><span style={{ color: 'var(--gv-ink2)' }}>same time, window before</span></div>
    </div>
  )
}

function StackedBars({ kind, data }) {
  const rows = chartRows(kind, data)
  const series = seriesOf(kind, data).filter(s => s.total > 0 || SERIES[kind].length <= 3)
  return (
    <div style={{ height: 230 }} data-testid="gv-plot">
      <ResponsiveContainer width="100%" height="100%">
        <ComposedChart data={rows} margin={{ top: 4, right: 8, left: 0, bottom: 0 }} accessibilityLayer>
          <CartesianGrid vertical={false} stroke="var(--gv-grid)" />
          <XAxis dataKey="label" tick={AXIS} axisLine={{ stroke: 'var(--gv-axis)' }} tickLine={false} interval="preserveStartEnd" minTickGap={24} />
          <YAxis allowDecimals={false} tick={AXIS} width={34} axisLine={false} tickLine={false} />
          <Tooltip content={<SeriesTooltip kind={kind} />} cursor={{ stroke: 'var(--gv-axis)' }} isAnimationActive={false} />
          {series.map(s => <Bar key={s.id} dataKey={s.id} name={s.label} stackId="a" fill={s.color} stroke="var(--gv-surface)" strokeWidth={1} maxBarSize={24} isAnimationActive={false} />)}
          {data.previous_total > 0 ? <Line type="monotone" dataKey="previous" name="Same time, window before" stroke="var(--gv-ink2)" strokeWidth={2} strokeDasharray="5 4" dot={false} isAnimationActive={false} /> : null}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  )
}

function footerText(kind, data, range, d, unit) {
  const warned = kind === 'loops' && data.warned ? ` ${data.warned} warning${data.warned === 1 ? '' : 's'} of the same limits are not counted (a warning stops nothing).` : ''
  const none = data.previous_total === 0 ? ' No data in the window before, so no comparison line.' : ''
  const partial = ' The first bucket starts at the window start, so it and its comparison value are partial.'
  return `${unit} per ${UNIT_WORDS[data.unit] || 'bucket'}, UTC. ${data.total} in the last ${RANGE_WORDS[range]}: ${d.text}.${warned}${none}${partial}`
}

/* A stacked-bars chart of one kind (firings, tools, secrets, loops), from a read `load` = {loading, error, data}. */
export function SeriesChart({ kind, load, range, filtered, testid }) {
  const data = load.data
  const state = chartState({ loading: load.loading, error: load.error, data, chart: kind, filtered, range })
  const ready = state.kind === 'ready'
  const series = ready ? seriesOf(kind, data).filter(s => s.total > 0 || SERIES[kind].length <= 3) : []
  const legend = <Legend items={[...series, ...(ready && data.previous_total > 0 ? [{ id: 'previous', label: 'Same time, window before', dashed: true, color: 'var(--gv-ink2)', total: data.previous_total }] : [])]} />
  const unit = (CHART_TEXT[kind] || {}).unit
  const d = ready ? delta(data.total, data.previous_total, range) : null
  return (
    <ChartFrame testid={testid || `gv-${kind}`} chart={kind} state={state} summary={ready ? summaryText(kind, data, range, filtered) : ''}
      table={ready ? tableModel(kind, data) : null} legend={legend}
      footer={ready ? footerText(kind, data, range, d, unit) : null}>
      {ready ? <StackedBars kind={kind} data={data} /> : null}
    </ChartFrame>
  )
}

/* Horizontal bars: label, a bar of segments (one colour per category), the count and share. Each bar is keyboard focusable and
   named for a screen reader; the figures are always visible beside the bar, so no tooltip gates a value. */
function BarList({ bars, segments, unit, linkTo, linkTitle }) {
  const max = bars.reduce((a, b) => Math.max(a, b.count), 0) || 1
  return (
    <ul className="space-y-1.5" data-testid="gv-bars">
      {bars.map(b => {
        const named = `${b.label}: ${b.count} ${unit}${b.share ? `, ${b.share} of all` : ''}. ${segments.filter(s => b[s.key] > 0).map(s => `${s.label} ${b[s.key]}`).join(', ')}`
        return (
          <li key={b.key} className="grid grid-cols-[minmax(0,9rem)_1fr_auto] items-center gap-2 text-[11px] font-mono" data-testid={`gv-bar-${b.key}`}>
            {linkTo ? <Link to={linkTo} title={linkTitle} className="truncate text-cyan-300 hover:underline" data-testid="gv-bar-link">{b.label}</Link> : <span className="truncate text-gray-200" title={b.label}>{b.label}</span>}
            <div className="h-4 flex gap-[2px] rounded-sm" style={{ width: `${Math.max(2, Math.round(100 * b.count / max))}%`, minWidth: 4 }} tabIndex={0} role="img" aria-label={named} title={named}>
              {segments.filter(s => b[s.key] > 0).map(s => <span key={s.key} className="gv-swatch h-full first:rounded-l last:rounded-r" style={{ background: s.color, flex: b[s.key] }} />)}
            </div>
            <span className="text-gray-300 tabular-nums whitespace-nowrap">{b.count}{b.share ? <span className="text-gray-500"> · {b.share}</span> : null}</span>
          </li>
        )
      })}
    </ul>
  )
}

const ACTION_SEGS = [{ key: 'warn', label: 'Warn', color: slotVar(1) }, { key: 'block', label: 'Block or stop', color: slotVar(2) }]
const TOOL_SEGS = [['approved', 'Approved', 1], ['rejected_user', 'Refused by the user', 2], ['denied_rule', 'Denied by a rule', 3], ['denied_hook', 'Denied by a hook', 4], ['failed', 'Ran and failed', 5]]
  .map(([id, label, slot]) => ({ key: id, label, color: slotVar(slot) }))

/* A horizontal-bar chart: kind 'rules' | 'clients' (from a firings read) or 'toolsBy' (from a tools read). */
export function BarsChart({ kind, load, range, filtered, testid }) {
  const data = load.data
  const state = chartState({ loading: load.loading, error: load.error, data, chart: kind, filtered, range })
  const ready = state.kind === 'ready'
  const bars = !ready ? [] : kind === 'rules' ? ruleBars(data, range) : kind === 'clients' ? clientBars(data) : toolBars(data).map(b => ({ ...b, ...b.by }))
  const segs = kind === 'toolsBy' ? TOOL_SEGS : ACTION_SEGS
  const unit = (CHART_TEXT[kind] || {}).unit
  // a bar-less read (every action was a shadow, or none carried this key) is an empty chart, not an empty list
  const st = ready && !bars.length ? { kind: 'empty', reason: state.reason || `Nothing to rank in the last ${RANGE_WORDS[range]}.` } : state
  return (
    <ChartFrame testid={testid || `gv-${kind}`} chart={kind} state={st} summary={ready ? barSummary(kind, bars, range, filtered) : ''} table={ready ? barTable(kind === 'toolsBy' ? 'tools' : kind, bars) : null}
      legend={<Legend items={segs.map(s => ({ id: s.key, label: s.label, color: s.color }))} />}
      footer={ready ? (kind === 'rules' ? `Top ${bars.length} by actions in the last ${RANGE_WORDS[range]}. A rule name opens the Rules tab.` : kind === 'clients' ? `By the client of the run; ${bars.reduce((a, b) => a + b.count, 0)} actions shown.` : `Top ${bars.length} tools by refusals. Tool names are shown as the client sent them.`) : null}>
      {ready ? <BarList bars={bars} segments={segs} unit={unit} linkTo={kind === 'rules' ? '?tab=rules' : undefined} linkTitle={kind === 'rules' ? 'Open the Rules tab' : undefined} /> : null}
    </ChartFrame>
  )
}

/* The one line shown where the graphs are hidden because a run or Session ID is picked. */
export function GraphsHiddenNote() {
  return <div className="text-[11px] font-mono text-gray-500" data-testid="gv-hidden-note">The graphs cover the whole window, so they are hidden while a scope is picked. Switch to Overall to see them.</div>
}

/* The guard-health strip: four tiles of the same structure as the Overview tiles. */
export function HealthStrip({ firings, tools, range }) {
  const tiles = healthTiles(firings.data, tools.data, range)
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 items-stretch" data-testid="gv-health" role="group" aria-label={`Guard health, last ${RANGE_WORDS[range]}`}>
      {tiles.map(t => (
        <StatTile key={t.key} testid={`gv-health-${t.key}`} label={t.label} value={t.value} sub={t.sub} view={t.to ? { to: t.to } : undefined} tone={t.value === '—' ? 'text-gray-500' : 'text-white'}>
          {t.note ? <div className="text-[10px] font-mono text-gray-500 mt-1 break-words">{t.note}</div> : null}
        </StatTile>
      ))}
    </div>
  )
}

/* The shared controls row: one range switch and one client filter above every chart they scope. */
function Controls({ range, setRange, sel, note }) {
  return (
    <div className="space-y-2" data-testid="gv-controls">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <RangeSwitch value={range} onChange={setRange} />
        {note ? <span className="text-[10px] font-mono text-gray-500">{isLong(note, VISIBLE_HINT_WORDS) ? <InfoTip label="About these graphs" align="right">{note}</InfoTip> : note}</span> : null}
      </div>
      <ClientFilter list={sel.list} selected={sel.selected} onChange={sel.setSelected} disabled={sel.down} note={sel.down ? 'The client filter is unavailable on this core; the graphs show every client.' : ''} announce={false} groupLabel="Filter the graphs by client" />
    </div>
  )
}

/* Guard page: health strip, firings by action, top rules, by client, loop and runaway stops. */
export default React.memo(function GuardGraphs({ scoped = false }) {
  const { range, setRange, sel, filtered } = useGuardGraphs()
  const q = sel.down ? '' : sel.clientsQ
  const firings = useSeries('firings', range, q)
  const loops = loopsLoad(firings)  // the loop stops ride on the firings answer: one scan of the events, not two
  const tools = useSeries('tools', range, q)
  const total = firings.data && typeof firings.data.total === 'number' && firings.data.available !== false ? firings.data.total : null
  return (
    <Collapsible testid="guard-graphs" title="Guard graphs" defaultOpen className="gv-root"
      summary={total === null ? '' : `${total} guard action${total === 1 ? '' : 's'} in the last ${RANGE_WORDS[range]}`}>
      <Controls range={range} setRange={setRange} sel={sel} note="Counts of acted-on guard actions, UTC buckets, against the window before." />
      {scoped ? <div className="text-[11px] font-mono text-gray-500" data-testid="gv-scope-note">The graphs cover the whole window, not the runs picked above.</div> : null}
      <HealthStrip firings={firings} tools={tools} range={range} />
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 items-stretch">
        <div className="lg:col-span-2"><SeriesChart kind="firings" load={firings} range={range} filtered={filtered} /></div>
        <BarsChart kind="rules" load={firings} range={range} filtered={filtered} />
        <BarsChart kind="clients" load={firings} range={range} filtered={filtered} />
        <div className="lg:col-span-2"><SeriesChart kind="loops" load={loops} range={range} filtered={filtered} /></div>
      </div>
    </Collapsible>
  )
})

/* Security tab: secret and personal-data findings over time. */
export const SecretsGraph = React.memo(function SecretsGraph() {
  const { range, setRange, sel, filtered } = useGuardGraphs()
  const secrets = useSeries('secrets', range, sel.down ? '' : sel.clientsQ)
  return (
    <Collapsible testid="guard-graph-secrets" title="Findings over time" defaultOpen className="gv-root"
      summary={secrets.data && secrets.data.available !== false && typeof secrets.data.total === 'number' ? `${secrets.data.total} in the last ${RANGE_WORDS[range]}` : ''}>
      <Controls range={range} setRange={setRange} sel={sel} note="Counts of requests with a finding, never the matched text." />
      <SeriesChart kind="secrets" load={secrets} range={range} filtered={filtered} />
    </Collapsible>
  )
})

/* Tool decisions tab: outcomes over time and the tools refused most. */
export const ToolGraphs = React.memo(function ToolGraphs() {
  const { range, setRange, sel, filtered } = useGuardGraphs()
  const tools = useSeries('tools', range, sel.down ? '' : sel.clientsQ)
  return (
    <Collapsible testid="guard-graph-tools" title="Tool decisions over time" defaultOpen className="gv-root"
      summary={tools.data && tools.data.available !== false && typeof tools.data.total === 'number' ? `${tools.data.total} tool calls in the last ${RANGE_WORDS[range]}` : ''}>
      <Controls range={range} setRange={setRange} sel={sel} note="Tool calls the client sent a result for, UTC buckets, against the window before." />
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 items-stretch">
        <SeriesChart kind="tools" load={tools} range={range} filtered={filtered} />
        <BarsChart kind="toolsBy" load={tools} range={range} filtered={filtered} />
      </div>
    </Collapsible>
  )
})
