import React, { createContext, useContext, useMemo } from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../../store'
import { readContextKey } from '../../../api'
import useLoad from '../useLoad'
import StatTile from '../StatTile'
import NoData from '../NoData'
import StatusBadge from '../StatusBadge'
import DataTable from '../DataTable'
import InfoTip from '../InfoTip'
import CapabilityGate from '../CapabilityGate'
import { Section, NoCell, useIsAdmin, MANAGE_REASON } from '../Wf'
import ModelsView from '../../models/ModelsView'
import { fetchJson } from '../../../runsShared'
import { sharedJson, hourAlignedSince } from '../../../ds/sharedRead'
import { rangeHours } from '../../../ds/scope'
import { stageRows, totals, pageGuide, eligibleRows, dictionaryTop } from '../../../ds/compressionView'
import { money, costRows } from '../../../ds/cost'
import { accountApi } from '../../../workspaceApi'
import { StageTable, ReachSection, ShadowSection, ActionsNote, BandsSection, DictionarySection } from '../../../pages/Compression'
import StoryTip from '../StoryTip'
import OutputSplitPanel from '../OutputSplit'
import { savingsStory } from '../../../ds/tabStories'
import { CostTile, UsedBar } from '../../../pages/account/Cost'

/* The Cost dashboard's panels. Compression panels are the components of the Savings tab (imported, not rebuilt), fed by the
   reads that tab makes (the same URLs and swr keys); the account panels use the same /api/account/cost read as the account
   Cost page. Range: the dashboard's global range, kept to what each read understands. */

const Ctx = createContext(null)
const useComp = () => useContext(Ctx)
const COMP_RANGES = ['24h', '7d', '30d']

export function CompressionData({ range = '30d', children }) {
  const r = COMP_RANGES.includes(range) ? range : '30d'
  const hours = rangeHours(r)
  const since = useMemo(() => hourAlignedSince(hours), [hours])
  const [ov] = useLoad(() => sharedJson(`/api/overview?since=${encodeURIComponent(since)}`, fetchJson, readContextKey()), [since], { swr: `/api/overview?window=${r}` })
  const [reach] = useLoad(() => fetchJson(`/api/compression/scope?range=${r}`), [r], { soft: null, swr: `/api/compression/scope?range=${r}` })
  const [shadow] = useLoad(() => fetchJson(`/api/compression/shadow?range=${r}`), [r], { soft: null, swr: `/api/compression/shadow?range=${r}` })
  const [dict] = useLoad(() => fetchJson('/api/dictionary'), [], { soft: null })
  const isAdmin = useIsAdmin()
  const dictTop = useMemo(() => dictionaryTop(dict.data), [dict.data])
  const rows = useMemo(() => stageRows(ov.data && ov.data.graph && ov.data.graph.nodes), [ov.data])
  const t = totals(ov.data && ov.data.compression)
  const g = pageGuide(rows)
  const idle = useMemo(() => eligibleRows(rows), [rows])
  const manageWhy = isAdmin ? 'Edit via cc.config.json until config API lands' : MANAGE_REASON
  const loaded = !!ov.data
  const value = { ov, dictTop, reach, shadow, rows, t, g, idle, manageWhy, loaded, nothing: loaded && !t.tokens && !rows.some(x => x.acted) }
  return (
    <Ctx.Provider value={value}>
      {r !== range ? <p className="cc-text-meta font-mono text-amber-300" role="note" data-testid="comp-range-note">The savings panels (smaller by, requests touched, stages, reach, would-save) read {r === '30d' ? 'the last 30 days' : r}: they have no {range} range. The figures above follow the range you picked.</p> : null}
      {children}
    </Ctx.Provider>
  )
}

export function SmallerByPanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return <StatTile label="Smaller by" testid="comp-pct" value={c.nothing ? 'needs data' : `${c.t.pct.toFixed(1)}%`} sub="share of the uncompressed input that was removed"
    guide={{ answers: 'How much smaller the input got', watch: 'a falling share', healthy: true }} />
}
export function TouchedPanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return (
    <StatTile label="Requests touched" testid="comp-touched" value="No data available" tone="text-gray-400" sub="share of requests a stage changed"
      guide={{ answers: 'How many requests had something to compress?', watch: 'more than 20% of tokens untouched', healthy: true }}>
      <div className="mt-1"><NoData id="comp.touched" compact /></div>
    </StatTile>
  )
}
export function QualityPanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return (
    <StatTile label="Quality change" testid="comp-quality" value="No data available" tone="text-gray-400" sub="score of compressed against uncompressed"
      guide={{ answers: 'Did compression hurt quality?', watch: 'a drop of 0.05 or more', healthy: true }}>
      <div className="mt-1"><NoData id="comp.bands" compact /></div>
    </StatTile>
  )
}
export function StagesPanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return <StatTile label="Stages acting" testid="comp-stages" value={`${c.rows.filter(r => r.acted).length} of ${c.rows.length}`} sub="compression stages that changed at least one request"
    guide={{ answers: 'Which levers are in use', watch: c.g.watch, healthy: c.g.healthy, action: c.g.action }} />
}
export function StageTablePanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return <StageTable rows={c.rows} g={c.g} manageWhy={c.manageWhy} empty="needs data: no pipeline steps recorded in this range" />
}
export function ReachPanel() {
  const c = useComp()
  return c ? <CapabilityGate id="ui:compression-reach" what="What compression could touch"><ReachSection reach={c.reach} /></CapabilityGate> : null
}
export function ShadowPanel() {
  const c = useComp()
  return c ? <CapabilityGate id="feature:compression-shadow" what="What compression would save"><ShadowSection shadow={c.shadow} /></CapabilityGate> : null
}
export function IdlePanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return (
    <Section title="Where nothing was eligible" testid="comp-idle" hint={<>Looked at, not changed <InfoTip label="What eligible means">Requests a stage looked at and did not change (ran minus acted)</InfoTip></>}
      guide={{ answers: 'Where did compression not act, and why?', watch: 'more than 20% of tokens untouched', healthy: !c.idle.length, action: { label: 'Review runs where it did not act', to: '/runs' } }}>
      {!c.idle.length ? <div className="text-xs text-gray-500 font-mono">Every request a stage looked at was changed.</div> : c.idle.map(i => (
        <div key={i.id} className="flex flex-wrap gap-x-4 border-t border-white/5 py-1.5 text-xs font-mono text-gray-300">
          <span className="w-40 text-white">{i.label}</span><span className="w-44">{i.n.toLocaleString('en-US')} requests</span><NoCell id="comp.idle" label="why: reason not recorded" />
        </div>))}
      <NoData id="comp.idle" compact />
    </Section>
  )
}
export function BandsPanel() {
  const c = useComp()
  return c && c.loaded ? <BandsSection /> : null
}
export function DictionaryPanel() {
  const c = useComp()
  return c && c.loaded ? <DictionarySection dictTop={c.dictTop} /> : null
}
export function ActionsPanel() {
  const c = useComp()
  return c && c.loaded ? <ActionsNote manageWhy={c.manageWhy} /> : null
}
export function SavingsStoryPanel() {
  const c = useComp()
  if (!c || !c.loaded) return null
  return <StoryTip story={savingsStory(c.ov.data && c.ov.data.compression)} testid="savings-story" />
}
export function ModelsDrillPanel() { return <ModelsView /> }

/* ---- the account Cost page's own tiles (shared mode: /api/account/cost) ---- */
const ACCOUNT_WINDOWS = ['period', '7d', '30d', '90d']
const accountWindow = (range) => (ACCOUNT_WINDOWS.includes(range) ? range : 'period')

const AccCtx = createContext(null)
export function AccountCostData({ range = 'period', children }) {
  const win = accountWindow(range)
  const shared = useStore((s) => s.catalogContext && s.catalogContext.mode === 'shared')
  const [q] = useLoad(() => (shared ? accountApi.cost(win) : Promise.resolve(null)), [win, shared])
  return <AccCtx.Provider value={{ q, win, shared }}>{children}</AccCtx.Provider>
}

export function ForecastPanel() {
  const a = useContext(AccCtx)
  if (!a || !a.shared) {
    return (
      <div className="glass-card p-4" data-testid="tile-forecast">
        <div className="cc-text-meta uppercase tracking-wider text-gray-500 font-mono">Forecast · this month</div>
        <div className="mt-1"><NoData id="mini.forecast" compact reason="a forecast needs a workspace budget; this install has none" /></div>
      </div>
    )
  }
  const data = a.q.data
  if (!data) return a.q.error ? <div className="glass-card p-4 text-xs text-red-400 font-mono" data-testid="tile-forecast">Could not load the forecast: {a.q.error}</div> : null
  return <CostTile testid="tile-forecast" label="Forecast · this month" value={money((data.totals || {}).forecast_micros, 'micros')} sub="at this month's pace" />
}

/* "Output spend: thinking vs acting" of the account Cost page: it reads the account cost totals, so it has data in shared mode only. */
export function OutputSplitWidget() {
  const a = useContext(AccCtx)
  if (!a || !a.shared) {
    return <div className="glass-card p-4" data-testid="tile-output-split"><div className="cc-text-meta uppercase tracking-wider text-gray-500 font-mono">Output spend: thinking vs acting</div><div className="mt-1 text-xs text-gray-500 font-mono">needs data: the thinking and acting split is read from the account cost totals (shared mode only)</div></div>
  }
  const data = a.q.data
  return data ? <OutputSplitPanel totals={data.totals || {}} /> : null
}

const count = (n) => (Number(n) || 0).toLocaleString('en-US')

/* "Spend by workspace" with budget status (account Cost > Overview): the same rows and columns as that page's table. */
export function WorkspaceSpendTable() {
  const a = useContext(AccCtx)
  const data = a && a.q.data
  const rows = costRows(data).map(r => ({ ...r, key: r.unattributed ? '_unattributed' : r.id }))
  const columns = [
    { key: 'name', label: 'Workspace', sortable: true, render: r => (r.unattributed
      ? <span className="text-gray-500" title="LLM calls that belong to no run">Unattributed</span>
      : <span className="flex items-center gap-2"><Link className="text-cyan-300 hover:underline" to={`/account/cost/w/${r.id}`}>{r.name}</Link>{r.archived && <StatusBadge status="archived" />}</span>) },
    { key: 'spendUsd', label: 'Spend', sortable: true, align: 'right', render: r => money(r.spendUsd) },
    { key: 'limitUsd', label: 'Budget', sortable: true, align: 'right', render: r => (r.limitUsd === null ? '—' : <span title={r.enforce ? `enforce: ${r.enforce}` : undefined}>{money(r.limitUsd)}</span>) },
    { key: 'used', label: 'Used', render: r => (r.unattributed ? '' : <UsedBar badge={r.badge} />) },
    { key: 'forecastUsd', label: 'Forecast', sortable: true, align: 'right', render: r => (r.unattributed ? '' : money(r.forecastUsd)) },
    { key: 'cacheUsd', label: 'Cache', sortable: true, align: 'right', render: r => money(r.cacheUsd) },
    { key: 'compressionUsd', label: 'Compr.', sortable: true, align: 'right', render: r => money(r.compressionUsd) },
    { key: 'requests', label: 'Requests', sortable: true, align: 'right', render: r => (
      <span title={r.unpriced ? `${r.unpriced} unpriced (no price: shown at $0 here; budgets charge them at the default price)` : undefined}>{count(r.requests)}{r.unpriced ? <span className="text-amber-300"> *</span> : null}</span>) },
    { key: 'blocked', label: 'Blocked', sortable: true, align: 'right', render: r => (r.unattributed ? '' : <span className={r.blocked ? 'text-red-300' : ''} title={`${count(r.warned)} warned`}>{count(r.blocked)}</span>) },
  ]
  return (
    <DataTable testid="cost-table" columns={columns} rows={rows} rowKey="key" loading={!!a && a.q.loading} error={a ? a.q.error : ''}
      empty={{ title: 'No workspaces', body: 'Create a workspace in Account › Workspaces.' }} />
  )
}

export const COST_PANELS = {
  spend_forecast: ForecastPanel,
  comp_smaller_by: SmallerByPanel,
  comp_touched: TouchedPanel,
  comp_quality: QualityPanel,
  comp_stages: StagesPanel,
  comp_stage_table: StageTablePanel,
  comp_reach: ReachPanel,
  comp_shadow: ShadowPanel,
  comp_idle: IdlePanel,
  models_drill: ModelsDrillPanel,
  comp_bands: BandsPanel,
  comp_dictionary: DictionaryPanel,
  comp_actions: ActionsPanel,
  savings_story: SavingsStoryPanel,
  output_split: OutputSplitWidget,
}
