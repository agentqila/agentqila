import React from 'react'
import InfoTip from '../ds/InfoTip'
import StatTile from '../ds/StatTile'
import { ChartCard, StackedColumns, Lines, HBars, Histogram } from './ModelCharts'
import {
  detailSeries, histogramLabel, contextGauge, emptyState, chartSummary, colorOf, modelName, fmtUsd, fmtMs, fmtPct, fmtInt, fmtTokens, DASH,
} from '../../ds/modelAnalytics'

// The detail of one model (the selected row): spend and calls over time, latency distribution, cache hit over time, who uses it
// (client, agent type), context use against the model's window, cost per call and the tools it asked for. One chart per measure.
// `state` is a useLoad state of GET /api/models/{model}/series; `row` the display row of the summary (for the headline figures).

const ctxBar = (g) => (
  <div data-testid="context-gauge">
    {g.state === 'ok' ? (
      <>
        <div role="meter" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round((g.p95Pct || 0) * 100)} aria-label={`p95 request uses ${fmtPct(g.p95Pct, 1)} of the context window`}
          className="relative h-3 rounded bg-white/10 overflow-hidden">
          <div className="absolute inset-y-0 left-0" style={{ width: `${Math.min(100, Math.max(0.5, (g.maxPct || 0) * 100))}%`, background: 'var(--mv-s7, #9085e9)', opacity: 0.45 }} aria-hidden="true" />
          <div className="absolute inset-y-0 left-0" style={{ width: `${Math.min(100, Math.max(0.5, (g.p95Pct || 0) * 100))}%`, background: 'var(--mv-s1, #3987e5)' }} aria-hidden="true" />
        </div>
        <div className="mt-1 flex justify-between text-[10px] font-mono text-gray-500 tabular-nums"><span>0</span><span>{fmtTokens(g.window)} tokens</span></div>
      </>
    ) : null}
    <p className="text-[11px] font-mono text-gray-300 mt-1">{g.text}</p>
    {g.state === 'ok' ? <p className="text-[10px] font-mono text-gray-500">Dark bar: p95 request. Pale bar: largest request. <InfoTip label="About input tokens">Input tokens include cache reads and writes.</InfoTip></p> : null}
  </div>
)

export default function ModelDetail({ model, row, state, range, colors, onReload, onClose, filtered = false }) {
  const name = modelName(model)
  const d = state && state.data
  const raw = (row && row.raw) || {}
  let body
  if (state && state.loading && !d) {
    body = <p className="text-xs font-mono text-gray-500" role="status" data-testid="detail-loading">Reading {name}</p>
  } else if (state && state.error && !d) {
    body = (
      <div className="text-xs font-mono text-amber-300" role="alert" data-testid="detail-error">
        Could not read the detail of {name}: {state.error}{' '}
        <button type="button" onClick={onReload} className="text-cyan-300 underline">Try again</button>
      </div>
    )
  } else if (!d) {
    body = <p className="text-xs font-mono text-gray-500" data-testid="detail-none">No detail was returned for {name}.</p>
  } else {
    const s = detailSeries(d)
    const colMap = colors[model] ? { [model]: colors[model] } : {}
    const stackPoints = (field) => s.points.map((p) => ({ t: p.t, label: p.label, values: { [model]: p[field] }, total: p[field] }))
    const costPts = stackPoints('cost')
    const callPts = s.points.map((p) => ({ t: p.t, label: p.label, values: { [model]: p.calls > 0 ? p.calls : null }, total: p.calls > 0 ? p.calls : null }))
    const latPts = s.points.map((p) => ({ label: p.label, values: { p50: p.p50_ms, p95: p.p95_ms } }))
    const cachePts = s.points.map((p) => ({ label: p.label, values: { hit: p.cache_hit } }))
    const lineColors = { p50: 'var(--mv-s3, #199e70)', p95: 'var(--mv-s2, #d95926)', hit: colorOf(colMap, model) }
    const g = contextGauge(d.context)
    const cl = (d.by_client || []).map((r) => ({ key: r.key, label: r.label, value: r.calls, text: `${fmtInt(r.calls)} calls · ${r.unpriced_requests >= r.calls ? 'unpriced' : `${r.cost_approximate ? '≈' : ''}${fmtUsd(r.cost, 2)}`}`, note: r.cache_hit != null ? `cache hit ${fmtPct(r.cache_hit)}` : '' }))
    const ag = (d.by_agent_type || []).map((r) => ({ key: r.key || 'main', label: r.label, value: r.calls, text: `${fmtInt(r.calls)} calls · ${r.unpriced_requests >= r.calls ? 'unpriced' : `${r.cost_approximate ? '≈' : ''}${fmtUsd(r.cost, 2)}`}` }))
    const tools = d.tools && d.tools.available ? d.tools.rows.map((t) => ({ key: t.tool, label: t.tool, value: t.calls, text: `${fmtInt(t.calls)} calls` })) : []
    const hist = (d.latency_histogram || []).map((b) => ({ label: histogramLabel(b), calls: b.calls }))
    const hasHist = hist.some((b) => b.calls > 0)
    const q = { range, filtered }
    body = (
      <div className="space-y-4">
        {d.available === false ? <p className="text-xs font-mono text-amber-300" role="alert" data-testid="detail-unavailable">{d.reason || 'This read was stopped before it finished.'}</p> : null}
        <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-5 gap-4 items-stretch" data-testid="detail-tiles">
          <StatTile label="Calls" value={fmtInt(d.calls)} sub={`${row ? row.share : DASH} of all calls`} />
          <StatTile label="Spent" value={row ? `${row.spend.text}` : DASH} sub={row && row.spend.note ? row.spend.note : 'priced calls only'} tone={row && row.spend.flag ? 'text-amber-400' : 'text-white'} />
          <StatTile label="Cost per call" value={fmtUsd(d.cost_per_call, 4)} sub={d.cost_per_call == null ? 'no priced call' : 'priced calls'} />
          <StatTile label="Cache hit rate" value={row ? row.hit : DASH} sub={row ? `${row.saved} saved by cache` : ''} />
          <StatTile label="p95 latency" value={row ? row.p95 : DASH} sub={row ? `avg ${row.avgMs}${row.p95Title ? ' · n < 20' : ''}` : ''} />
        </div>
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 items-stretch">
          <ChartCard testid="detail-spend" title="Spend over time" question={`How much did ${name} cost in each bucket?`}
            summary={chartSummary('series', costPts.map((p) => ({ cost: p.total })), { ...q, field: 'cost', label: `Spend of ${name}`, fmt: (v) => fmtUsd(v, 2) })}
            empty={s.spend.hasData ? null : emptyState('cost', q)} table={{ columns: ['Bucket', 'Spend'], rows: s.points.map((p) => [p.label, p.cost == null ? DASH : fmtUsd(p.cost, 4)]) }}>
            <StackedColumns points={costPts} keys={[model]} colors={colMap} />
          </ChartCard>
          <ChartCard testid="detail-calls" title="Calls over time" question={`How many calls did ${name} take in each bucket?`}
            summary={chartSummary('series', callPts.map((p) => ({ calls: p.total })), { ...q, field: 'calls', label: `Calls of ${name}`, fmt: fmtInt })}
            empty={s.calls.hasData ? null : emptyState('calls', q)} table={{ columns: ['Bucket', 'Calls'], rows: s.points.map((p) => [p.label, p.calls ? fmtInt(p.calls) : DASH]) }}>
            <StackedColumns points={callPts} keys={[model]} colors={colMap} fmt={fmtInt} />
          </ChartCard>
          <ChartCard testid="detail-latency" title="Latency over time" question={`How long did ${name} take per call, typical (p50) and slow (p95)?`}
            summary={chartSummary('series', s.points, { ...q, field: 'p95_ms', label: `p95 latency of ${name}`, fmt: fmtMs })}
            empty={s.latency.hasData ? null : emptyState('timing', q)} legend={[{ key: 'p50', label: 'p50', color: lineColors.p50 }, { key: 'p95', label: 'p95', color: lineColors.p95 }]}
            table={{ columns: ['Bucket', 'p50', 'p95'], rows: s.points.map((p) => [p.label, fmtMs(p.p50_ms), fmtMs(p.p95_ms)]) }}>
            <Lines points={latPts} keys={['p50', 'p95']} colors={lineColors} fmt={fmtMs} />
          </ChartCard>
          <ChartCard testid="detail-cache" title="Cache hit over time" question="What share of input tokens came from the prompt cache in each bucket?"
            summary={chartSummary('series', s.points, { ...q, field: 'cache_hit', label: `Cache hit rate of ${name}`, fmt: (v) => fmtPct(v) })}
            empty={s.cache.hasData ? null : emptyState('cache', q)} table={{ columns: ['Bucket', 'Cache hit'], rows: s.points.map((p) => [p.label, fmtPct(p.cache_hit)]) }}>
            <Lines points={cachePts} keys={['hit']} colors={lineColors} fmt={(v) => fmtPct(v)} extraMax={1} />
          </ChartCard>
          <ChartCard testid="detail-histogram" title="Latency distribution" question="How are the calls spread across latency ranges?"
            summary={chartSummary('hist', d.latency_histogram, q)} empty={hasHist ? null : emptyState('timing', q)}
            table={{ columns: ['Latency', 'Calls'], rows: hist.map((b) => [b.label, fmtInt(b.calls)]) }}>
            <Histogram bins={hist} color={colorOf(colMap, model)} />
          </ChartCard>
          <ChartCard testid="detail-context" title="Context use" question={`How full is ${name}'s context window per request?`}
            summary={g.text} empty={g.state === 'none' ? emptyState('calls', q) : null}>
            {ctxBar(g)}
          </ChartCard>
          <ChartCard testid="detail-clients" title="By client" question={`Which clients called ${name}, and what did each spend?`}
            summary={chartSummary('bars', cl.map((r) => ({ label: r.label, value: r.text })), { label: `Clients of ${name}`, fmt: String })}
            empty={cl.length ? null : emptyState('calls', q)} table={{ columns: ['Client', 'Calls · spend'], rows: cl.map((r) => [r.label, r.text]) }}>
            <HBars rows={cl} color={colorOf(colMap, model)} />
          </ChartCard>
          <ChartCard testid="detail-agents" title="By agent type" question={`Which kinds of agent (main or sub-agent) used ${name}?`}
            summary={chartSummary('bars', ag.map((r) => ({ label: r.label, value: r.text })), { label: `Agent types of ${name}`, fmt: String })}
            empty={ag.length ? null : emptyState('calls', q)} table={{ columns: ['Agent type', 'Calls · spend'], rows: ag.map((r) => [r.label, r.text]) }}>
            <HBars rows={ag} color={colorOf(colMap, model)} />
          </ChartCard>
          <ChartCard testid="detail-tools" title="Top tools it called" question={`Which tools did ${name} ask the client to run most?`}
            summary={chartSummary('bars', tools.map((r) => ({ label: r.label, value: r.text })), { label: `Tools requested by ${name}`, fmt: String })}
            empty={tools.length ? null : (d.tools && d.tools.available === false ? { title: 'No data in this window', reason: d.tools.reason } : emptyState('tools', q))}
            table={{ columns: ['Tool', 'Calls'], rows: tools.map((r) => [r.label, r.text]) }}>
            <HBars rows={tools} color={colorOf(colMap, model)} />
          </ChartCard>
        </div>
      </div>
    )
  }
  return (
    <div className="space-y-3" data-testid="model-detail">
      <div className="flex items-center gap-2">
        <span aria-hidden="true" className="inline-block w-3 h-3 rounded-sm" style={{ background: colorOf(colors, model) }} />
        <h4 className="text-sm font-bold text-white break-all">{name}</h4>
        {raw && raw.provider ? <span className="text-[11px] font-mono text-gray-500">{raw.provider}{raw.family ? ` · ${raw.family}` : ''}</span> : null}
        <button type="button" onClick={onClose} className="ml-auto text-[11px] font-mono text-cyan-300 hover:underline">Close the detail</button>
      </div>
      {body}
    </div>
  )
}
