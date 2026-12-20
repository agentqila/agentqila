import React, { useEffect } from 'react'
import { fmtTime } from '../../../ds/format'
import Alert from '../Alert'
import NoData from '../NoData'
import StatWidget from './StatWidget'
import SeriesWidget from './SeriesWidget'
import BarWidget from './BarWidget'
import TableWidget from './TableWidget'
import PanelWidget from './PanelWidget'
import useWidgetQuery from './useWidgetQuery'
import { errorReason, widgetState } from '../../../ds/widgets'

// The server's as-of is an ISO time with microseconds: shown as a short local time; anything that is not a date stays as sent.
const asOfText = (v) => { const t = Date.parse(v); return Number.isFinite(t) ? fmtTime(t, { year: true }) : String(v) }

/* The state machine of one widget, from its query state q = {loading, revalidating, data, error}:
     loading  skeleton (the previous answer, when there is one, stays in place: state is 'ok' then)
     error    the reason and a Retry button: never blank, zero or green
     empty    a genuinely empty result: the capture-register "No data" marker (spec.no_data), never a 0
     ok       the chart / tile / table of spec.kind
   Exported separately from <Widget> so it renders from plain values. The wrapper carries spec.testid (the testid is data). */
export function WidgetBody({ spec, filter, q, schema, panels, onRetry }) {
  const testid = spec.testid || undefined
  if (spec.kind === 'panel') {
    return <div data-testid={testid} data-widget-kind="panel" data-state="ok" className="h-full min-w-0"><PanelWidget spec={spec} filter={filter} panels={panels} /></div>
  }
  const state = widgetState(spec, q)
  const result = q && q.data
  const common = { 'data-testid': testid, 'data-widget-kind': spec.kind, 'data-state': state }
  if (state === 'loading') {
    return <div {...common} className="glass-card p-4 h-full min-w-0 animate-pulse" aria-busy="true"><div className="cc-text-meta uppercase tracking-wider text-gray-400 font-mono">{spec.title || spec.metric || ''}</div><div className="mt-2 text-gray-500 font-mono text-sm">Loading…</div></div>
  }
  if (state === 'error') {
    return (
      <div {...common} className="glass-card p-4 h-full min-w-0">
        <div className="cc-text-meta uppercase tracking-wider text-gray-400 font-mono mb-2">{spec.title || spec.metric || ''}</div>
        <Alert tone="error" title="Could not load" testid={testid ? `${testid}-error` : undefined}
          action={<button type="button" className="px-2 py-1 rounded border border-white/30 text-xs font-mono text-gray-100 hover:bg-white/10" data-testid="widget-retry" onClick={onRetry}>Retry</button>}>
          {errorReason(q)}
        </Alert>
      </div>
    )
  }
  if (state === 'empty') {
    return (
      <div {...common} className="glass-card p-4 h-full min-w-0">
        <div className="cc-text-meta uppercase tracking-wider text-gray-400 font-mono">{spec.title || spec.metric || ''}</div>
        <div className="mt-2"><NoData id={spec.no_data || undefined} reason={spec.no_data ? undefined : 'Nothing recorded in this window yet.'} /></div>
      </div>
    )
  }
  const rows = result.rows
  const refreshing = q && q.revalidating
  const inner = spec.kind === 'stat' ? <StatWidget spec={spec} result={result} schema={schema} />
    : spec.kind === 'series' ? (/bar/.test(spec.chart_type || '') ? <BarWidget spec={spec} rows={rows} schema={schema} /> : <SeriesWidget spec={spec} rows={rows} schema={schema} />)
      : spec.kind === 'bar' ? <BarWidget spec={spec} rows={rows} schema={schema} />
        : spec.kind === 'table' ? <TableWidget spec={spec} result={result} schema={schema} />
          : <Alert tone="error" title="Unknown widget kind">{String(spec.kind)}</Alert>
  if (spec.kind === 'stat') return <div {...common} data-refreshing={refreshing ? 'yes' : 'no'} className="h-full min-w-0">{inner}</div>
  return (
    <div {...common} data-refreshing={refreshing ? 'yes' : 'no'} className="glass-card p-4 h-full min-w-0 flex flex-col">
      <div className="cc-text-meta uppercase tracking-wider text-gray-400 font-mono mb-2 flex items-center justify-between gap-2">
        <span>{spec.title || spec.metric || ''}</span>
        {result.asOf ? <span className="normal-case text-gray-500 truncate" data-testid="widget-as-of" title={String(result.asOf)}>as of {asOfText(result.asOf)}</span> : null}
      </div>
      <div className="flex-1 min-h-0">{inner}</div>
    </div>
  )
}

/* <Widget spec filter /> : one widget of a dashboard. Props: spec (widget spec, section 10.1), filter (global filter
   {range, workspace?, application?, agent?}), schema (GET /api/dashboards/schema, for labels and value kinds), panels
   (extra {name: Component}), fetcher (spec, filter) => Promise<{rows, asOf, error, empty, ...}> (ds/widgetsApi queryWidget) (tests; default POST /api/widgets/query),
   pollMs (default 60 s; 0 = no polling), onResult (called with each good answer: the dashboard footer shows the newest as-of). */
export default function Widget({ spec, filter, schema, panels, fetcher, pollMs, onResult }) {
  const [q, reload] = useWidgetQuery(spec, filter, { fetcher, pollMs })
  const answer = q && q.data
  useEffect(() => { if (onResult && answer && !answer.error) onResult(answer) }, [answer]) // eslint-disable-line react-hooks/exhaustive-deps -- onResult is stable
  return <WidgetBody spec={spec} filter={filter} q={q} schema={schema} panels={panels} onRetry={reload} />
}
