import React, { useMemo, useState } from 'react'
import InfoTip from '../ds/InfoTip'
import { useLocation } from 'react-router-dom'
import { paramModel } from '../../ds/costStory'
import { useStore } from '../../store'
import useLoad from '../ds/useLoad'
import { useOrgRead } from '../ds/useHubBase'
import Collapsible from '../ds/Collapsible'
import StatTile from '../ds/StatTile'
import Guide from '../ds/Guide'
import RangeSwitch from '../ds/RangeSwitch'
import SpendScopeNote from '../ds/SpendScopeNote'
import ClientFilter from '../ClientFilter'
import useClientSelection from '../useClientSelection'
import { fetchJson } from '../../runsShared'
import { clientTitle, controlState } from '../../ds/clientFilter'
import { ChartCard, StackedColumns, Lines, Donut } from './ModelCharts'
import ModelTable from './ModelTable'
import CompareStrip from './CompareStrip'
import ModelDetail from './ModelDetail'
import {
  tableRows, sortRows, nextSort, filterRows, providersOf, summaryTiles, toggleCompare, compareModels, colorMap, spendStack, latencyLines,
  shareSlices, emptyState, chartSummary, summaryUrl, seriesUrl, detailable, modelName, colorOf, fmtUsd, fmtMs, fmtInt, fmtPct, DASH, MAX_COMPARE,
} from '../../ds/modelAnalytics'
import StoryTip from '../ds/StoryTip'
import { modelsStory } from '../../ds/tabStories'

const DAYS = { '24h': 1, '7d': 7, '30d': 30 }
const GRID5 = 'grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 xl:grid-cols-5 gap-4 items-stretch'

/* The body of Cost > By model, drawn from a read state ({loading, data, error}) and the page's choices. Pure of fetching so the
   render tests can show every state (loading, failed, empty, partial, full). */
export function ModelsBody({ state, range, filtered, ui, on, detail, detailRow }) {
  const d = state && state.data
  const rows = useMemo(() => tableRows(d), [d])
  const colors = useMemo(() => colorMap((d && d.models) || []), [d])
  const q = { range, filtered }
  if (state && state.loading && !d) return <p className="text-xs font-mono text-gray-500" role="status" data-testid="models-loading">Reading model analytics</p>
  if (state && state.error && !d) {
    return (
      <div className="text-xs font-mono text-amber-300" role="alert" data-testid="models-error">
        Model analytics could not be read: {state.error}{' '}
        <button type="button" onClick={on.reload} className="text-cyan-300 underline">Try again</button>
      </div>
    )
  }
  if (!d) return <p className="text-xs font-mono text-gray-500" data-testid="models-none">No model analytics were returned.</p>
  const models = d.models || []
  const empty = !models.length
  const note = d.available === false
    ? <p className="text-xs font-mono text-amber-300" role="alert" data-testid="models-unavailable">{d.reason || 'This read was stopped before it finished.'}</p>
    : null
  const tiles = summaryTiles(d)
  const stack = spendStack(d)
  const lat = latencyLines(d)
  const by = ui.shareBy
  const share = shareSlices(models, by, colors)
  const shown = sortRows(filterRows(rows, { query: ui.query, provider: ui.provider }), ui.sort.key, ui.sort.dir)
  const unpricedModels = models.filter((m) => m.price_state === 'unpriced' || m.price_state === 'partly_unpriced')
  const legend = (keys) => keys.map((k) => ({ key: k, label: modelName(k), color: colorOf(colors, k) }))
  const sectionHidden = empty

  return (
    <div className="space-y-4" data-testid="models-body">
      {note}
      <div className={GRID5} data-testid="models-tiles">
        {tiles.map((t) => (
          <StatTile key={t.id} testid={`models-tile-${t.id}`} label={t.label} value={t.small ? <span className="text-base break-all">{t.value}</span> : t.value} sub={t.sub} />
        ))}
      </div>

      <Collapsible title="Charts" testid="models-charts" summary={empty ? 'nothing to draw' : `${models.length} model${models.length === 1 ? '' : 's'}`}>
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4 items-stretch">
          <div className="lg:col-span-2 min-w-0">
            <ChartCard testid="chart-spend" title="Spend by model over time" question="Which model took the money, and when?"
              summary={chartSummary('spend', stack, q)} empty={empty ? emptyState('calls', q) : stack.hasData ? null : emptyState('cost', q)}
              legend={legend(stack.keys)}
              table={{ columns: ['Bucket', ...stack.keys.map(modelName), 'Total'], rows: stack.points.map((p) => [p.label, ...stack.keys.map((k) => (p.values[k] == null ? DASH : fmtUsd(p.values[k], 4))), p.total == null ? DASH : fmtUsd(p.total, 4)]) }}>
              <StackedColumns points={stack.points} keys={stack.keys} colors={colors} />
            </ChartCard>
          </div>
          <div className="min-w-0">
            <ChartCard testid="chart-share" title={`Share of ${by === 'calls' ? 'calls' : 'spend'} by model`} question={by === 'calls' ? 'How are the calls split between models?' : 'How is the spend split between models?'}
              summary={chartSummary('share', share, { ...q, by })} empty={empty ? emptyState('calls', q) : share.slices.length ? null : emptyState('cost', q)}
              legend={null} table={{ columns: ['Model', 'Share'], rows: share.slices.map((s) => [modelName(s.model), fmtPct(s.share, 1)]) }}>
              <div className="flex gap-1 mb-2" role="group" aria-label="Share of">
                {['spend', 'calls'].map((k) => (
                  <button key={k} type="button" aria-pressed={by === k} onClick={() => on.shareBy(k)}
                    className={`px-2 py-0.5 text-[11px] font-mono rounded ${by === k ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{k === 'calls' ? 'Calls' : 'Spend'}</button>
                ))}
              </div>
              <Donut slices={share.slices} colors={colors} centre={by === 'calls' ? fmtInt(share.total) : fmtUsd(share.total, 2)} sub={by === 'calls' ? 'calls' : 'spend'} />
              {share.unpricedModels.length ? <p className="text-[10px] font-mono text-amber-400 mt-2" data-testid="share-unpriced">Not in the spend share (unpriced): {share.unpricedModels.map(modelName).join(', ')}</p> : null}
            </ChartCard>
          </div>
          <div className="lg:col-span-3 min-w-0">
            <ChartCard testid="chart-latency" title="Latency by model (p95)" question="Which model is slowest at the tail, and did that change?"
              summary={chartSummary('latency', lat, q)} empty={empty ? emptyState('calls', q) : lat.hasData ? null : emptyState('timing', q)} legend={legend(lat.keys)}
              table={{ columns: ['Bucket', ...lat.keys.map(modelName)], rows: lat.points.map((p) => [p.label, ...lat.keys.map((k) => fmtMs(p.values[k]))]) }}>
              <Lines points={lat.points} keys={lat.keys} colors={colors} fmt={fmtMs} />
            </ChartCard>
          </div>
        </div>
      </Collapsible>

      <Collapsible title="Models" testid="models-table-section" summary={empty ? 'none in this window' : `${shown.length} of ${models.length} shown`}>
        {empty ? (
          <div className="py-6 text-center" data-testid="models-empty">
            <p className="text-xs font-mono text-gray-300">{emptyState('calls', q).title}</p>
            <p className="text-[11px] font-mono text-gray-500">{emptyState('calls', q).reason}</p>
          </div>
        ) : (
          <>
            <p className="text-[11px] font-mono text-gray-500" data-testid="models-id-note">One row per recorded model id <InfoTip label="About model rows">Rows are per recorded model id: dated and provider-prefixed ids of the same model are separate rows.</InfoTip></p>
            <div className="flex flex-wrap items-center gap-2" data-testid="models-filter">
              <label className="flex items-center gap-2 px-3 py-1 rounded-full bg-black/40 border border-white/10 focus-within:border-cyan-400/60 min-w-[14rem]">
                <input type="search" value={ui.query} onChange={(e) => on.query(e.target.value)} aria-label="Filter models" placeholder="Filter models"
                  className="flex-1 bg-transparent outline-none text-[11px] font-mono text-gray-200 placeholder:text-gray-600" data-testid="models-filter-input" />
              </label>
              {providersOf(models).length > 1 ? (
                <label className="text-[11px] font-mono text-gray-400 flex items-center gap-1">Provider
                  <select value={ui.provider} onChange={(e) => on.provider(e.target.value)} className="bg-black/40 border border-white/10 rounded px-1 py-0.5 text-gray-200">
                    <option value="">All</option>
                    {providersOf(models).map((p) => <option key={p} value={p}>{p}</option>)}
                  </select>
                </label>
              ) : null}
              <span className="text-[11px] font-mono text-gray-500" role="status">{`Showing ${shown.length} of ${models.length}`}</span>
            </div>
            {shown.length ? (
              <ModelTable rows={shown} sort={ui.sort} onSort={on.sort} compare={ui.compare} onCompare={on.compare} open={ui.open} onOpen={on.open} colors={colors} compareFull={ui.compare.length >= MAX_COMPARE} />
            ) : <p className="text-[11px] font-mono text-gray-400" data-testid="models-no-match">No model matches this filter.</p>}
            {unpricedModels.length ? (
              <p className="text-[11px] font-mono text-amber-400" data-testid="models-unpriced-note">
                {unpricedModels.length === 1 ? '1 model is' : `${unpricedModels.length} models are`} not (fully) in the price table: {unpricedModels.map((m) => m.model || 'unknown').join(', ')}. Their calls are counted, their spend is not.
              </p>
            ) : null}
          </>
        )}
      </Collapsible>

      <Collapsible title="Compare models" testid="models-compare" summary={ui.compare.length ? `${ui.compare.length} selected` : 'pick 2 to 4 in the table'} defaultOpen={!sectionHidden}>
        <CompareStrip metrics={compareModels(d.models, ui.compare)} selected={ui.compare} colors={colors} onClear={on.clearCompare} />
      </Collapsible>

      {ui.open ? (
        <Collapsible title={`Detail of ${modelName(ui.open)}`} testid="models-detail">
          <ModelDetail model={ui.open} row={detailRow} state={detail} range={range} colors={colors} onReload={on.reloadDetail} onClose={() => on.open('')} filtered={filtered} />
        </Collapsible>
      ) : null}
    </div>
  )
}

/* Cost > By model. Reads the summary (and the open model's series) for the chosen range and clients; waits for the shell's catalog
   context first (the org-wide gate of the Cost headline): nothing is fetched while it is unknown. The routes serve the caller's workspace figures only, so a limited principal reads them too. */
export default function ModelsView() {
  const gate = useOrgRead()
  const isAdmin = useStore((st) => st.user && st.user.role === 'admin')
  const [range, setRange] = useState('24h')
  // a model link (ds/entityLinks: /cost/models?model=<id>) opens that model's detail
  const { search: locSearch } = useLocation()
  const [ui, setUi] = useState(() => ({ sort: { key: 'spend', dir: 'desc' }, query: '', provider: '', compare: [], open: paramModel(locSearch), shareBy: 'spend' }))
  const cs = useClientSelection(DAYS[range])
  const ctl = controlState({ unavailable: 0, listDown: cs.down, selected: cs.selected })
  const filtered = cs.selected.length > 0 && !(cs.all.length > 0 && cs.all.every((c) => cs.selected.includes(c)))
  const [summary, reload] = useLoad(() => (gate === 'wait' ? Promise.resolve(null) : fetchJson(summaryUrl(range, cs.clientsQ))), [gate, range, cs.clientsQ])
  const [detail, reloadDetail] = useLoad(() => (gate !== 'wait' && ui.open && detailable(ui.open) ? fetchJson(seriesUrl(ui.open, range, cs.clientsQ)) : Promise.resolve(null)), [gate, ui.open, range, cs.clientsQ])
  const on = {
    sort: (id) => setUi((u) => ({ ...u, sort: nextSort(u.sort, id) })),
    query: (query) => setUi((u) => ({ ...u, query })),
    provider: (provider) => setUi((u) => ({ ...u, provider })),
    compare: (m) => setUi((u) => ({ ...u, compare: toggleCompare(u.compare, m) })),
    clearCompare: () => setUi((u) => ({ ...u, compare: [] })),
    open: (open) => setUi((u) => ({ ...u, open })),
    shareBy: (shareBy) => setUi((u) => ({ ...u, shareBy })),
    reload, reloadDetail,
  }
  const rows = useMemo(() => tableRows(summary.data), [summary.data])
  const detailRow = rows.find((r) => r.model === ui.open) || null
  const waiting = gate === 'wait'
  const shared = useStore((st) => st.catalogContext && st.catalogContext.mode === 'shared')
  return (
    <div className="space-y-4" data-testid="models-page">
      <div className="glass-card p-5 space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="text-sm font-bold text-gray-200 flex items-center gap-2">By model<span> · {clientTitle(cs.selected, cs.all)}</span><StoryTip story={modelsStory(summary.data)} testid="models-story" /></h3>
            <p className="text-[11px] text-gray-500">Spend, speed, caching and reliability of each model that answered a call</p>
          </div>
          <RangeSwitch value={range} onChange={setRange} />
        </div>
        {shared ? <p className="text-[11px] text-gray-300" data-testid="models-workspace-note">Figures for this workspace (not the whole organization).</p> : null}
        <SpendScopeNote className="text-[11px] text-gray-400" />
        <ClientFilter list={cs.list} selected={cs.selected} onChange={cs.setSelected} disabled={ctl.disabled} note={ctl.note} />
        {filtered ? <p className="text-[11px] text-gray-500">The figures on this tab follow the selected clients.</p> : null}
        <Guide answers="Which model costs what, how fast it answers, and how often it fails?" watch="an unpriced model, a high failure rate, or one model above 60% of spend" healthy={false} action={{ label: 'Open Budgets', to: '/admin/budgets' }} allowed={!!isAdmin} denyReason="Needs the admin role" />
      </div>
      {waiting
        ? <p className="text-xs font-mono text-gray-500" role="status" data-testid="models-wait">Reading model analytics</p>
        : <ModelsBody state={summary} range={range} filtered={filtered} ui={ui} on={on} detail={detail} detailRow={detailRow} />}
    </div>
  )
}
