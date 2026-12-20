import React, { useMemo } from 'react'
import { Link } from 'react-router-dom'
import StatTile from '../../components/ds/StatTile'
import NeedsAttention from '../../components/ds/NeedsAttention'
import { DataHandledLive } from '../../components/ds/DataHandled'
import useLoad from '../../components/ds/useLoad'
import NoData from '../../components/ds/NoData'
import Guide from '../../components/ds/Guide'
import MiniTiles from '../../components/ds/MiniTiles'
import { catalogApi, accountApi, r1Api } from '../../workspaceApi'
import { auditHighlights, bannerSegments, budgetPanel, forecastMonth, forecastTile, grantsByLevel } from '../../ds/homeParts'
import { changeType, isChange } from '../../ds/auditLog'
import { QualityKpi } from '../../components/ds/AgenticRows'
import { A2ASection, ActivitySection, AgentsSection, AccessSection, AuditPanel, BreachesSection, BudgetPanel, GrantsPanel, HomeBanner, NamespaceTrends, QualitySection, TaggedPanel, ToolsSection } from './HomeSections'
import { explorerPath, kindLabel } from '../../ds/explorer'
import { qualifyItems } from '../../ds/attention'
import { BUDGET_WORD, budgetState, guardView, compareChildren, dailySeries, gateAdmin, grantsSummary, grantsText, levelAttention, runSplit } from '../../ds/levelHome'
import { usd } from './common'
import LoadNotes from '../../components/ds/LoadNotes'

/* Home of an organization, catalog or schema: figure tiles with reading guides, a Needs-attention list, a spend comparison
   of what is one level lower (links to drill down) and the Data handled strip. Built from the node answer (`detail`), the
   light /home read (daily spend, schema budgets) and, for a manager, the node's grants; every missing figure is left out
   or says 'needs data'. Props: detail (GET /api/catalog/nodes/{id}), index (ds/explorer buildIndex), base (explorer base
   path), isAdmin. */
export default function LevelHome({ detail, index, base, isAdmin }) {
  const node = detail.node
  const kind = node.kind
  const canManage = detail.can_manage === true
  const [homeState] = useLoad(() => catalogApi.home(node.id), [node.id], { soft: null })
  const home = homeState.data
  const [grantState] = useLoad(() => (canManage ? catalogApi.grants(node.id) : null), [node.id, canManage], { soft: null })
  const grantList = grantState.data
  // Admin-only extras, read lazily: the audit log (highlights) and, on the organization, the API tokens. A refusal is shown as such.
  const [{ data: auditRows, error: auditError }] = useLoad(() => (isAdmin ? r1Api.audit(100) : Promise.resolve(null)), [node.id, isAdmin])
  const [{ data: tokenRows, error: tokenError }] = useLoad(() => (isAdmin && kind === 'org' ? accountApi.tokens() : Promise.resolve(null)), [node.id, isAdmin, kind])

  const sums = detail.child_summaries
  const budgets = home && home.budgets
  const model = useMemo(() => {
    const kids = (id) => (index.children.get(id) || []).map(c => index.byId.get(c)).filter(Boolean)
    const schemas = kind === 'org' ? kids(node.id).flatMap(c => kids(c.id)) : kind === 'catalog' ? kids(node.id) : []
    const schemaRows = compareChildren(schemas, sums, budgets)
    let rows = schemaRows
    if (kind === 'org') {
      rows = compareChildren(kids(node.id), Object.fromEntries(kids(node.id).map(c => {
        const mine = schemaRows.filter(r => (index.byId.get(r.id) || {}).parent === c.id)
        const month = mine.some(r => r.month_usd !== null) ? mine.reduce((a, r) => a + (r.month_usd || 0), 0) : null
        const runs = mine.some(r => r.runs !== null) ? mine.reduce((a, r) => a + (r.runs || 0), 0) : null
        const assets = mine.some(r => r.assets !== null) ? mine.reduce((a, r) => a + (r.assets || 0), 0) : null
        return [c.id, { month_usd: month, runs, assets }]
      })), null)
    }
    return { schemaRows, rows }
  }, [kind, node.id, index, sums, budgets])

  const split = runSplit(model.schemaRows)
  const grants = grantsSummary(grantList)
  const summary = detail.summary || {}
  const series = dailySeries(home && home.spend_daily)
  const paths = { permissions: explorerPath(base, node.id, 'permissions'), assets: explorerPath(base, node.id, 'assets'),
    budgets: '/admin/budgets', assign: '/admin/namespaces', child: id => explorerPath(base, id) }
  const items = gateAdmin(levelAttention({ kind, node, summary, rows: model.rows, schemaRows: model.schemaRows, split, grants, canManage, paths }), isAdmin)
  // one concrete thing per node (`${detector}:${node id}`, made safe for the key); the title (it carries the count) is the evidence
  const nodeItems = qualifyItems(items, node.id)
  // the reads behind the list: a failed one means the list cannot say it is all clear
  const attnSources = [{ name: 'home figures', state: homeState.data ? 'Measured' : homeState.error ? 'Unavailable' : 'loading' },
    ...(canManage ? [{ name: 'grants', state: grantState.data ? 'Measured' : grantState.error ? 'Unavailable' : 'loading' }] : [])]

  const adminGuide = { allowed: isAdmin, denyReason: 'Ask an org admin' }
  const b = kind === 'namespace' ? budgetState(summary.month_usd, summary.budget_usd) : null
  const withBudget = model.schemaRows.filter(r => !r.unassigned && r.budget.status !== 'none')
  const flagged = withBudget.filter(r => r.budget.status === 'near' || r.budget.status === 'over')
  const kinds = kind === 'namespace' && summary.assets && typeof summary.assets === 'object' ? Object.entries(summary.assets) : []
  const assetTotal = kinds.reduce((a, [, n]) => a + n, 0)
  const childWord = kind === 'org' ? 'Catalogs' : 'Schemas'
  const hasSpend = typeof summary.month_usd === 'number'
  const gv = guardView(home && home.guard)

  // Month forecast and the budget panel from the month so far (the month total is the node summary's).
  const childBudgetSum = budgets ? Object.values(budgets).filter(x => typeof x === 'number').reduce((a, x) => a + x, 0) : null
  const levelBudget = kind === 'namespace' ? summary.budget_usd : (childBudgetSum || null)
  const forecast = hasSpend ? forecastMonth(summary.month_usd, levelBudget) : null
  const high = items.some(i => i.severity === 'high')
  const banner = bannerSegments({ spent: hasSpend ? summary.month_usd : null, budget: levelBudget, forecast })
  const tone = high ? 'bad' : (forecast && forecast.overBy) || items.length ? 'warn' : 'ok'
  const first = items.length ? items[0] : null

  return (
    <div className="space-y-4" data-testid="level-home" data-kind={kind}>
      <LoadNotes loads={[['home figures', homeState], ['grants', grantState]]} />
      <HomeBanner segments={banner} tone={tone} />
      <Guide answers={kind === 'org' ? 'Is the account healthy this month?' : kind === 'catalog' ? 'Is this catalog on track?' : 'Is this namespace healthy?'}
        watch={kind === 'namespace' ? 'over budget, quality below 0.85' : 'forecast above budget, tagging under 90%'} healthy={!first}
        action={first ? { label: first.action.label, to: first.action.to } : { label: 'Open Budgets', to: paths.budgets }}
        allowed={!(first && first.allowed === false)} denyReason="Ask an org admin" />
      <NeedsAttention items={nodeItems} sources={attnSources} emptyText="Nothing needs attention here" />
      <MiniTiles grants={grants ? grants.total : null} forecast={hasSpend ? forecastTile(summary.month_usd, levelBudget) : { noData: 'mini.forecast', tone: 'none' }} isAdmin={isAdmin} />
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <StatTile testid="home-spend" label="Spend · this month" value={hasSpend ? usd(summary.month_usd) : 'needs data'}
          sub={kind === 'namespace' ? `${summary.runs ?? 0} runs` : `${summary.namespaces ?? 0} schemas`}
          trend={{ values: series, higherIsBetter: false }}
          guide={{ answers: 'What did runs here cost this month?', watch: 'a jump with no matching traffic', healthy: !flagged.length && !(b && (b.status === 'near' || b.status === 'over')),
            action: kind === 'namespace' ? { label: 'Review budget', to: paths.budgets } : { label: `Compare ${childWord.toLowerCase()}`, to: explorerPath(base, node.id) }, ...(kind === 'namespace' ? adminGuide : {}) }} />
        {kind === 'namespace' ? (
          <StatTile testid="home-budget" label="Budget · monthly" value={b.status === 'none' ? 'No budget' : `${usd(summary.month_usd)} / ${usd(summary.budget_usd)}`}
            badge={<span className="text-[10px] font-mono text-gray-400">{b.pct === null ? BUDGET_WORD.none : `${b.pct}% · ${BUDGET_WORD[b.status]}`}</span>}
            sub={b.status === 'none' ? 'advisory; set one to be warned early' : 'advisory'}
            guide={{ answers: 'Is this schema on track against its limit?', watch: 'a budget used up before month end', healthy: b.status === 'ok' || b.status === 'none', action: { label: 'Review budget', to: paths.budgets }, ...adminGuide }} />
        ) : (
          <StatTile testid="home-budget" label="Budgets · schemas" value={withBudget.length ? `${withBudget.length} of ${model.schemaRows.filter(r => !r.unassigned).length}` : 'none set'}
            sub={withBudget.length ? `${flagged.length} near or over` : 'no schema has a budget yet'}
            guide={{ answers: 'Which schemas are on track against their limit?', watch: 'any schema near or over', healthy: !flagged.length, action: { label: 'Review budgets', to: paths.budgets }, ...adminGuide }} />
        )}
        <StatTile testid="home-runs" label="Runs · this month" value={summary.runs ?? 'needs data'}
          sub={split ? `${split.assigned} assigned · ${split.unassigned} unassigned` : kind === 'namespace' ? 'assigned to this schema' : ''}
          guide={{ answers: 'Which runs belong here?', watch: 'runs with no schema', healthy: !(split && split.unassigned > 0), action: { label: 'Assign runs', to: paths.assign }, ...adminGuide }} />
        {kind === 'namespace' ? (
          <StatTile testid="home-assets" label="Assets" value={assetTotal}
            sub={kinds.length ? kinds.map(([k, n]) => `${kindLabel(k)} ${n}`).join(' · ') : 'none registered'}
            guide={{ answers: 'What can be used from this schema?', watch: 'an empty schema', healthy: assetTotal > 0, action: { label: 'Open assets', to: paths.assets } }} />
        ) : (
          <StatTile testid="home-assets" label={childWord} value={model.rows.length} sub={`${model.schemaRows.reduce((a, r) => a + (r.assets || 0), 0)} assets in ${kind === 'org' ? 'all schemas' : 'these schemas'}`}
            guide={{ answers: `What is inside this ${kind}?`, watch: 'a level with nothing registered', healthy: true }} />
        )}
        {canManage ? (
          <StatTile testid="home-grants" label="Grants" value={grants ? `${grants.principals} ${grants.principals === 1 ? 'principal' : 'principals'}` : 'needs data'}
            sub={grants ? grantsText(grants) : 'could not be read'}
            guide={{ answers: 'Who can use this?', watch: 'broad grants you did not expect', healthy: !!grants && grants.total > 0, action: { label: 'Open permissions', to: paths.permissions } }} />
        ) : null}
        <StatTile testid="home-warnings" label="Warnings · 7 days" value={gv ? `${gv.warnings} warn · ${gv.blocks} block` : 'needs data'}
          sub={gv ? (gv.url ? <Link to={gv.url} className="text-cyan-300 hover:underline">{gv.runs} {gv.runs === 1 ? 'run' : 'runs'} with an event</Link> : 'no run had an event') : 'guard figures could not be read'}
          guide={{ answers: 'Are guard limits being hit here?', watch: 'any block', healthy: !!gv && gv.blocks === 0, action: { label: 'Open Safety', to: '/guard' } }} />
        {kind === 'catalog' ? <StatTile testid="home-tagged-kpi" label="Tagged assets" value="—" sub={<NoData id="home.tagged-kpi" compact reason="assets carry no owner or data class" />}
          guide={{ answers: 'Can policies use the tags?', watch: 'under 90% tagged', healthy: false, action: { label: 'Tag assets', to: '/admin/namespaces' }, ...adminGuide }} /> : null}
        {kind === 'namespace' ? <QualityKpi namespace={node.id} /> : null}
        {kind === 'namespace' ? <StatTile testid="home-agents-kpi" label="Agents" value="—" sub={<NoData id="home.agents-count" compact reason="agents are not counted per namespace" />}
          guide={{ answers: 'Which agents run here?', watch: 'a paused agent', healthy: false, action: { label: 'Open Runs', to: '/runs' } }} /> : null}
        {kind === 'org' ? <StatTile testid="home-xorg-kpi" label="Cross-org calls · breaches" value="—" sub={<NoData id="home.xorg-kpi" compact reason="not recorded yet" />}
          guide={{ answers: 'Is anything crossing orgs or breaking policy?', watch: 'denied calls, Critical breaches', healthy: false, action: { label: 'Open Safety', to: '/guard' } }} /> : null}
      </div>
      {kind !== 'namespace' && model.rows.length ? (
        <div className="glass-card p-3" data-testid="home-compare">
          <h3 className="text-sm font-bold text-white mb-2">{childWord} by spend this month</h3>
          <ul className="divide-y divide-white/5 text-xs font-mono">
            {model.rows.slice(0, 8).map(r => (
              <li key={r.id} className="py-1.5 flex flex-wrap items-center gap-x-3 gap-y-1">
                <Link to={explorerPath(base, r.id)} className="text-cyan-300 hover:underline min-w-[8rem]">{r.name}</Link>
                <span className="text-gray-200 w-20 text-right">{usd(r.month_usd)}</span>
                <span className="text-gray-500 w-16 text-right">{r.share === null ? '—' : `${r.share}%`}</span>
                <span className="flex-1 min-w-[6rem] h-1.5 rounded bg-white/10 overflow-hidden" aria-hidden="true">
                  {r.share !== null ? <span className="block h-full bg-cyan-400/60" style={{ width: `${r.share}%` }} /> : null}
                </span>
                <span className="text-gray-500 w-24 text-right">{r.runs ?? '—'} runs</span>
                {r.budget.status !== 'none' ? <span className="text-gray-400 w-32 text-right">{r.budget.pct}% · {BUDGET_WORD[r.budget.status]}</span> : <span className="w-32" />}
              </li>
            ))}
          </ul>
          {model.rows.length > 8 ? <div className="text-[10px] text-gray-500 font-mono mt-1">Top 8 of {model.rows.length}; the table below lists all.</div> : null}
        </div>
      ) : null}
      {kind === 'namespace' ? <><AgentsSection /><ActivitySection /><ToolsSection /></> : null}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <BudgetPanel rows={budgetPanel({ spent: hasSpend ? summary.month_usd : null, budget: levelBudget, forecast, childBudgetSum: kind === 'namespace' ? null : childBudgetSum })} isAdmin={isAdmin} />
        {kind === 'namespace' ? <QualitySection namespace={node.id} /> : <GrantsPanel levels={grantsByLevel(grantList)} manageTo={paths.permissions} expiring={null} />}
      </div>
      {kind === 'org' ? <><A2ASection /><BreachesSection guard={home && home.guard} /><AccessSection tokens={tokenRows} tokensError={tokenError && String(tokenError.message || tokenError)} /></> : null}
      {kind === 'catalog' ? <div className="grid grid-cols-1 lg:grid-cols-2 gap-3"><TaggedPanel /><AuditPanel rows={isAdmin && auditRows ? auditHighlights(auditRows, changeType, isChange) : null} error={!isAdmin ? 'Needs the admin role' : auditError && String(auditError.message || auditError)} /></div> : null}
      <DataHandledLive scope={kind === 'namespace' ? `Namespace ${node.name}` : node.name} scopeNote="Organization-wide figures: data handling is not recorded per schema." />
      {kind === 'namespace' ? <NamespaceTrends namespace={node.id} /> : null}
    </div>
  )
}
