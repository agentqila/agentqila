import { useEffect } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import LookingFromTree from '../../components/ds/LookingFromTree'
import DataTable from '../../components/ds/DataTable'
import EmptyState from '../../components/ds/EmptyState'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { budgetBadge, exhausted, money, reasonText, reconciliationBadge, resetsText, windowLabel } from '../../ds/cost'
import { accountApi } from '../../workspaceApi'
import { useStore } from '../../store'
import { wsPath } from '../../shell'
import { AccountGate } from './common'
import { UsedBar, WindowPicker, useCostWindow } from './Cost'

// Account › Cost › one workspace (slice 4 spec 7.3): its budget status, the ledger vs usage reconciliation of the
// period, and spend by principal, by model and by day. The tab is in the URL (/account/cost/w/:ws/:tab), the window
// in the query. Every figure and status is the server's; this page only formats them.

const TABS = [['principals', 'Principals'], ['models', 'Models'], ['daily', 'Daily']]

function count(n) {
  return (Number(n) || 0).toLocaleString('en-US')
}

function Row({ k, children }) {
  return (
    <div className="grid grid-cols-[10rem_1fr] gap-4 py-2 border-b border-white/5">
      <dt className="text-gray-500 text-xs pt-0.5">{k}</dt><dd className="text-gray-200 text-sm">{children}</dd>
    </div>
  )
}

function Summary({ d, win }) {
  const b = d.budget
  const status = b && b.status && typeof b.status === 'object' ? b.status : null
  const badge = budgetBadge(b ? status : null)
  const rec = d.reconciliation
  const recBadge = reconciliationBadge(rec)
  return (
    <dl className="max-w-4xl" data-testid="cost-ws-summary">
      <Row k={`Spend · ${windowLabel(win)}`}>
        <span className="font-mono">{money(d.spend_micros, 'micros')}</span>
        <span className="text-xs text-gray-500"> · {count(d.requests)} {Number(d.requests) === 1 ? 'request' : 'requests'}
          {d.unpriced_requests ? ` · ${count(d.unpriced_requests)} unpriced (no price: shown at $0 here; budgets charge them at the default price)` : ''}</span>
      </Row>
      <Row k="Budget">
        {b ? (
          <span className="block space-y-1" data-testid="cost-ws-budget">
            <span className="flex flex-wrap items-center gap-3">
              <span className="font-mono">{money(status && status.spent_micros, 'micros')} of {money(b.limit_usd)}</span>
              <UsedBar badge={badge} />
              <span className="text-xs text-gray-500">warn at {b.warn_pct}% · {b.enforce === 'block' ? 'blocks' : 'warns'} at the limit
                {status && resetsText(status.resets_at_s) ? ` · ${resetsText(status.resets_at_s)}` : ''}</span>
            </span>
            <span className="block text-xs text-gray-400">{reasonText(status && status.reason)}</span>
          </span>
        ) : <span className="text-gray-500" data-testid="cost-ws-budget">No budget</span>}
      </Row>
      <Row k="Forecast · this month"><span className="font-mono" data-testid="cost-ws-forecast">{exhausted(status) ? '—' : money(d.forecast_micros, 'micros')}</span></Row>
      <Row k="Provider cache savings"><span className="font-mono">{money(d.cache_savings_usd)}</span></Row>
      <Row k="AQ compression savings"><span className="font-mono">{money(d.compression_savings_usd)}</span></Row>
      <Row k="Warned / blocked">{count(d.warned)} / <span className={d.blocked ? 'text-red-300' : ''}>{count(d.blocked)}</span></Row>
      {rec && (
        <Row k={`Reconciliation · ${rec.period || d.period || ''}`}>
          <span className="flex flex-wrap items-center gap-3" data-testid="cost-ws-reconciliation">
            <span className="font-mono text-xs">proxy ledger {money(rec.ledger_micros, 'micros')} · usage {money(rec.usage_micros, 'micros')}</span>
            {recBadge && <StatusBadge status={recBadge.status} label={recBadge.label} />}
            <span className="text-[11px] text-gray-500">{count(rec.replicas)} {Number(rec.replicas) === 1 ? 'replica' : 'replicas'}</span>
          </span>
        </Row>
      )}
    </dl>
  )
}

const FIGURES = [
  { key: 'spend_micros', label: 'Spend', sortable: true, align: 'right', render: r => money(r.spend_micros, 'micros') },
  { key: 'requests', label: 'Requests', sortable: true, align: 'right', render: r => count(r.requests) },
  { key: 'cache_savings_usd', label: 'Cache savings', sortable: true, align: 'right', render: r => money(r.cache_savings_usd) },
  { key: 'unpriced_requests', label: 'Unpriced', sortable: true, align: 'right', render: r => count(r.unpriced_requests) },
]

function Table({ d, tab }) {
  if (tab === 'models') {
    return <DataTable testid="cost-ws-models" rows={d.models || []} rowKey="model" defaultSort={{ key: 'spend_micros', dir: 'desc' }}
      columns={[{ key: 'model', label: 'Model', sortable: true, render: r => <span className="font-mono text-gray-200">{r.model}</span> }, ...FIGURES]}
      empty={{ title: 'No LLM calls in this window' }} />
  }
  if (tab === 'daily') {
    return <DataTable testid="cost-ws-daily" rows={d.daily || []} rowKey="day" defaultSort={{ key: 'day', dir: 'desc' }}
      columns={[{ key: 'day', label: 'Day (UTC)', sortable: true, render: r => <span className="font-mono">{r.day}</span> },
        { key: 'spend_usd', label: 'Spend', sortable: true, align: 'right', render: r => money(r.spend_usd) },
        { key: 'requests', label: 'Requests', sortable: true, align: 'right', render: r => count(r.requests) },
        { key: 'cache_savings_usd', label: 'Cache savings', sortable: true, align: 'right', render: r => money(r.cache_savings_usd) }]}
      empty={{ title: 'No LLM calls in this window' }} />
  }
  return <DataTable testid="cost-ws-principals" rows={d.principals || []} rowKey="principal_id"
    defaultSort={{ key: 'spend_micros', dir: 'desc' }} search={{ placeholder: 'Search principals…', fields: ['principal_id'] }}
    columns={[{ key: 'principal_id', label: 'Principal', sortable: true, render: r => <span className="font-mono text-gray-200">{r.principal_id || '—'}</span> }, ...FIGURES]}
    empty={{ title: 'No LLM calls in this window' }} />
}

function Detail() {
  const { ws, tab } = useParams()
  const [params] = useSearchParams()
  const q = params.toString()
  const [win, setWin] = useCostWindow()
  const setCrumbName = useStore(s => s.setCrumbName)
  // A 404 (unknown or foreign workspace) is an answer, not an error; anything else can be retried.
  const [{ data: d, error, loading }, reload] = useLoad(() => accountApi.costWorkspace(ws, win).catch((e) => {
    if (e && e.status === 404) return { notFound: true }
    throw e
  }), [ws, win])
  const found = d && !d.notFound ? d : null
  useEffect(() => { setCrumbName(found && found.name); return () => setCrumbName(null) }, [found && found.name])
  if (d && d.notFound) {
    return <EmptyState testid="cost-ws-not-found" title="Workspace not found" body="It does not exist in this organization."
      action={{ label: 'Cost', to: '/account/cost' }} />
  }
  if (error) {
    return <EmptyState testid="cost-ws-error" title="Could not load this workspace's cost" body={error}
      action={{ label: 'Retry', onClick: reload }} />
  }
  if (loading && !d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!d) return null
  const b = d.budget
  const badge = b ? budgetBadge(b.status) : budgetBadge(null)
  const tabs = TABS.map(([id, label]) => ({ id, label, render: () => (
    <div className="space-y-4">
      <div className="flex justify-end"><WindowPicker value={win} onChange={setWin} /></div>
      <Summary d={d} win={win} />
      <Table d={d} tab={id} />
    </div>) }))
  return (
    <>
      <LookingFromTree />
      <DetailPage testid="account-cost-workspace" title={d.name || ws} subtitle={d.workspace_id || ws}
        badges={[{ status: badge.status, label: badge.label }, d.status === 'archived' ? { status: 'archived' } : null].filter(Boolean)}
        tabs={tabs} tab={tab || 'principals'} tabTo={id => `/account/cost/w/${ws}/${id}${q ? `?${q}` : ''}`} />
      <p className="mt-4 text-[11px] text-gray-500 flex gap-4">
        <Link className="text-cyan-300" to="/account/cost/budgets">Budgets</Link>
        <Link className="text-cyan-300" to={wsPath(ws, '/')}>Open the workspace</Link>
      </p>
    </>
  )
}

export default function CostWorkspace() {
  return <AccountGate><Detail /></AccountGate>
}
