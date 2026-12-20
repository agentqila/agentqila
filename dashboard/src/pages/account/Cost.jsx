import { PRICE_NOTE, scopeNote } from '../../ds/honestLabels'
import InfoTip from '../../components/ds/InfoTip'
import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { Bar, BarChart, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { BTN, day } from '../workspace/panels'
import {
  COST_WINDOWS, boundLine, budgetBadge, costRows, costTotals, dailySeries, enforceLine, failLine, money, reasonText,
  windowLabel,
} from '../../ds/cost'
import {
  CLASS_HELP, CLASS_LABELS, directionCards, discrepancyRows, jobFinished, jobText, kindLabel, reconcileError, runRow,
  truncatedNote,
} from '../../ds/gateways'
import { isScopeChange } from '../../api'
import { accountApi } from '../../workspaceApi'
import { AccountGate } from './common'
import Alert from '../../components/ds/Alert'
import LookingFromTree from '../../components/ds/LookingFromTree'
import OutputSplitPanel from '../../components/ds/OutputSplit'

// Account › Cost (slice 4 spec 7.3): org spend by workspace with budget status, forecast and both savings kept apart;
// the workspace budgets (set, change, remove); the org's cost rules fail mode. The tab is in the URL
// (/account/cost/:tab), the window in the query (?window=7d). Every figure and every budget status is the server's
// (cc_llm_usage priced by cc_rules::spend, status and forecast from budget.rs); this page only formats them.

// The Overview tab carries the header switch Dashboard | Classic (Classic is the Overview below, unchanged). The dashboard module imports this
// file, so it is loaded lazily; until it arrives Classic is shown.
const AccountCostOverview = lazy(() => import('../../components/ds/widgets/AccountCostOverview'))
const TABS = [['overview', 'Overview'], ['budgets', 'Budgets'], ['reconciliation', 'Reconciliation'], ['settings', 'Settings']]
const LINK_BTN = 'text-[11px] font-mono text-cyan-300 hover:text-cyan-200'
const DANGER_BTN = 'text-[11px] font-mono text-red-300 hover:text-red-200'
const BAR_TONE = { ok: 'bg-emerald-400/70', warning: 'bg-amber-400/80', exceeded: 'bg-red-400/80', blocked: 'bg-red-500/90' }
const SERIES = ['#22d3ee', '#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#60a5fa', '#fb923c', '#a3e635', '#94a3b8']

function Status({ text }) {
  return text ? <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{text}</p> : null
}

function when(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

function count(n) {
  return (Number(n) || 0).toLocaleString('en-US')
}

// The window of a cost read, from ?window= (an unknown value reads as the period).
export function useCostWindow() {
  const [params, setParams] = useSearchParams()
  const raw = params.get('window')
  const win = COST_WINDOWS.includes(raw) ? raw : 'period'
  const set = w => setParams(p => {
    const next = new URLSearchParams(p)
    if (w === 'period') next.delete('window')
    else next.set('window', w)
    return next
  }, { replace: true })
  return [win, set]
}

export function WindowPicker({ value, onChange }) {
  return (
    <label className="flex items-center gap-2 text-[11px] text-gray-500 font-mono">
      <span>Window:</span>
      <select aria-label="Window" value={value} onChange={e => onChange(e.target.value)}
        className="bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200">
        {COST_WINDOWS.map(w => <option key={w} value={w}>{windowLabel(w)}</option>)}
      </select>
    </label>
  )
}

// A budget's used share as a bar and its badge (budgetBadge of the server's status); "no budget" without one.
export function UsedBar({ badge }) {
  if (!badge || badge.status === 'none') return <span className="text-gray-600">no budget</span>
  const pct = badge.pct
  return (
    <span className="flex items-center gap-2 min-w-[11rem]" data-testid="used-bar" data-status={badge.status}>
      <span className="relative h-1.5 w-24 rounded bg-white/10 overflow-hidden" aria-hidden="true">
        {pct !== null && <span className={`absolute inset-y-0 left-0 ${BAR_TONE[badge.status] || 'bg-gray-500'}`}
          style={{ width: `${pct}%` }} />}
      </span>
      <span className="font-mono text-gray-300 w-10 text-right">{pct === null ? '—' : `${Math.round(pct)}%`}</span>
      <StatusBadge status={badge.status} label={badge.label} />
    </span>
  )
}

export function CostTile({ label, value, sub, testid }) {
  return (
    <div className="glass-card p-4" data-testid={testid}>
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{label}</div>
      <div className="text-xl font-bold mt-1 font-mono text-white">{value}</div>
      {sub ? <div className="text-[10px] text-gray-500 mt-1 font-mono">{sub}</div> : null}
    </div>
  )
}

// Daily spend stacked by workspace (micro-dollar heights; labels through money()).
export function DailyChart({ series }) {
  if (!series.rows.length) {
    return <div className="h-24 flex items-center justify-center text-gray-600 text-xs font-mono">No spend in this window</div>
  }
  const fmt = v => money(v, 'micros')
  return (
    <div className="h-56">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={series.rows} margin={{ top: 5, right: 10, bottom: 5, left: 10 }}>
          <XAxis dataKey="day" tick={{ fontSize: 10, fill: '#6b7280' }} tickFormatter={d => String(d).slice(5)} />
          <YAxis tick={{ fontSize: 10, fill: '#6b7280' }} tickFormatter={fmt} width={70} />
          <Tooltip formatter={(v, name) => [fmt(v), name]} contentStyle={{ background: '#0f172a', border: '1px solid rgba(255,255,255,0.1)', fontSize: 11 }} />
          <Legend wrapperStyle={{ fontSize: 11 }} />
          {series.keys.map((k, i) => (
            <Bar key={k.id} dataKey={k.id} name={k.name} stackId="spend" fill={SERIES[i % SERIES.length]} isAnimationActive={false} />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

export function Overview() {
  const [win, setWin] = useCostWindow()
  const [{ data, loading, error }] = useLoad(() => accountApi.cost(win), [win])
  const rows = costRows(data).map(r => ({ ...r, key: r.unattributed ? '_unattributed' : r.id }))
  const t = costTotals(rows)
  const totals = (data && data.totals) || {}
  const columns = [
    { key: 'name', label: 'Workspace', sortable: true, render: r => (r.unattributed
      ? <span className="text-gray-500" title="LLM calls that belong to no run">Unattributed</span>
      : <span className="flex items-center gap-2">
          <Link className="text-cyan-300 hover:underline" to={`/account/cost/w/${r.id}`}>{r.name}</Link>
          {r.archived && <StatusBadge status="archived" />}
        </span>) },
    { key: 'spendUsd', label: 'Spend', sortable: true, align: 'right', render: r => money(r.spendUsd) },
    { key: 'limitUsd', label: 'Budget', sortable: true, align: 'right', render: r => (r.limitUsd === null ? '—'
      : <span title={r.enforce ? `enforce: ${r.enforce}` : undefined}>{money(r.limitUsd)}</span>) },
    { key: 'used', label: 'Used', render: r => (r.unattributed ? '' : <UsedBar badge={r.badge} />) },
    { key: 'forecastUsd', label: 'Forecast', sortable: true, align: 'right', render: r => (r.unattributed ? '' : money(r.forecastUsd)) },
    { key: 'cacheUsd', label: 'Cache', sortable: true, align: 'right', render: r => money(r.cacheUsd) },
    { key: 'compressionUsd', label: 'Compr.', sortable: true, align: 'right', render: r => money(r.compressionUsd) },
    { key: 'requests', label: 'Requests', sortable: true, align: 'right', render: r => (
      <span title={r.unpriced ? `${r.unpriced} unpriced (no price: shown at $0 here; budgets charge them at the default price)` : undefined}>
        {count(r.requests)}{r.unpriced ? <span className="text-amber-300"> *</span> : null}</span>) },
    { key: 'blocked', label: 'Blocked', sortable: true, align: 'right', render: r => (r.unattributed ? ''
      : <span className={r.blocked ? 'text-red-300' : ''} title={`${count(r.warned)} warned`}>{count(r.blocked)}</span>) },
  ]
  return (
    <div className="space-y-4" data-testid="account-cost-overview">
      <div className="flex items-center justify-between gap-2">
        <p className="text-[11px] text-gray-500">
          Spend from recorded LLM usage, priced with the same table as the proxy ({PRICE_NOTE}: history moves if prices change). Forecasts are for this month.
        </p>
        <WindowPicker value={win} onChange={setWin} />
      </div>
      {data && (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3" data-testid="cost-tiles">
          <CostTile testid="tile-spend" label={`Spend · ${windowLabel(win)}`} value={money(totals.spend_micros, 'micros')}
            sub={`${t.budgetUsd ? `of ${money(t.budgetUsd)} budgeted · ` : ''}${count(totals.requests)} ${Number(totals.requests) === 1 ? 'request' : 'requests'}`} />
          <CostTile testid="tile-forecast" label="Forecast · this month" value={money(totals.forecast_micros, 'micros')}
            sub="at this month's pace" />
          <CostTile testid="tile-cache" label="Provider cache savings" value={money(totals.cache_savings_usd)}
            sub="cost without cache − cost" />
          <CostTile testid="tile-compression" label="AQ compression savings" value={money(totals.compression_savings_usd)}
            sub={`estimated, from compressed requests${scopeNote(data.compression_scope) ? ` · ${scopeNote(data.compression_scope)}` : ''}`} />
        </div>
      )}
      {data && <OutputSplitPanel totals={totals} />}
      <DataTable testid="cost-table" columns={columns} rows={rows} rowKey="key" loading={loading} error={error}
        empty={{ title: 'No workspaces', body: 'Create a workspace in Account › Workspaces.' }} />
      {data && (
        <div className="glass-card p-3 space-y-2" data-testid="cost-daily-chart">
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Daily spend by workspace</div>
          <DailyChart series={dailySeries(data)} />
        </div>
      )}
    </div>
  )
}

// The Set (or edit) budget dialog: limit, warning threshold and enforcement, each choice's consequence and, for a
// blocking budget, the overshoot bound in one line each.
function BudgetDialog({ budget, workspaces, onClose }) {
  const editing = !!budget
  const options = (workspaces || []).filter(w => w.status !== 'archived')
    .map(w => ({ value: w.id, label: w.name })).sort((a, b) => a.label.localeCompare(b.label))
  const fields = [
    ...(editing ? [] : [{ name: 'workspace', label: 'Workspace', type: 'select', required: true, options }]),
    { name: 'limit_usd', label: 'Monthly limit (USD)', type: 'text', required: true, placeholder: '500.00',
      help: 'Per UTC calendar month.',
      validate: v => (/^\d+(\.\d{1,2})?$/.test(String(v).trim()) ? null : 'A dollar amount with at most 2 decimals') },
    { name: 'warn_pct', label: 'Warn at (%)', type: 'number', required: true, default: 80, min: 1, max: 100,
      validate: v => (Number.isInteger(Number(v)) ? null : 'A whole percent') },
    { name: 'enforce', label: 'At the limit', type: 'select', required: true, default: 'warn',
      options: [{ value: 'warn', label: 'Warn' }, { value: 'block', label: 'Block' }],
      help: v => (
        <>
          <span className="block" data-testid="enforce-line">{enforceLine(v.enforce, Number(v.warn_pct))}</span>
          {v.enforce === 'block' && <span className="block mt-1" data-testid="bound-line">{boundLine()}</span>}
        </>) },
  ]
  const start = editing ? { limit_usd: budget.limit_usd, warn_pct: budget.warn_pct, enforce: budget.enforce } : undefined
  return (
    <CreateDialog title={editing ? `Budget · ${budget.name}` : 'Set budget'} submitLabel="Save" values={start}
      fields={fields} note="Applies on every proxy within 2 s."
      onSubmit={v => accountApi.putBudget(editing ? budget.workspace_id : v.workspace, {
        limit_usd: String(v.limit_usd).trim(), warn_pct: Number(v.warn_pct), enforce: v.enforce })}
      onClose={onClose} />
  )
}

// Department budgets: one cap on the spend of a department's workspaces together. The figures (spent, headroom, what can still be
// given to workspaces, the status word) are the server's (Rust scope_ladders); only an organization admin may set or remove one.
function DepartmentBudgetDialog({ budget, departments, options, onClose }) {
  const editing = !!budget
  const choices = (departments || []).filter(d => d.status !== 'archived').map(d => ({ value: d.id, label: d.name }))
    .sort((a, b) => a.label.localeCompare(b.label))
  const fields = [
    ...(editing ? [] : [{ name: 'department', label: 'Department', type: 'select', required: true, options: choices }]),
    { name: 'limit_usd', label: 'Monthly limit (USD)', type: 'text', required: true, placeholder: '2000.00',
      help: 'Caps the spend of all the department\'s workspaces together, per UTC calendar month.',
      validate: v => (/^\d+(\.\d{1,2})?$/.test(String(v).trim()) ? null : 'A dollar amount with at most 2 decimals') },
    { name: 'warn_pct', label: 'Warn at (%)', type: 'number', required: true, default: 80, min: 1, max: 100,
      validate: v => (Number.isInteger(Number(v)) ? null : 'A whole percent') },
    { name: 'enforce', label: 'At the limit', type: 'select', required: true, default: 'warn',
      options: (options && options.enforce) || [] },
  ]
  const start = editing ? { limit_usd: budget.limit_usd, warn_pct: budget.warn_pct, enforce: budget.enforce } : undefined
  return (
    <CreateDialog title={editing ? `Department budget · ${budget.name}` : 'Set department budget'} submitLabel="Save" values={start}
      fields={fields} note="A workspace budget may not exceed what the department budget has left, unless an organization admin sets it."
      onSubmit={v => accountApi.putDepartmentBudget(editing ? budget.department_id : v.department, {
        limit_usd: String(v.limit_usd).trim(), warn_pct: Number(v.warn_pct), enforce: v.enforce })}
      onClose={onClose} />
  )
}

function DepartmentBudgets() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.departmentBudgets(), [])
  const [dialog, setDialog] = useState(null)
  const [removing, setRemoving] = useState(null)
  const [msg, setMsg] = useState('')
  const [depError, setDepError] = useState('')
  const rows = ((data && data.department_budgets) || []).map(b => ({ ...b, st: b.budget_status || {} }))
  const open = budget => {
    setDepError('')
    if (budget) return setDialog({ budget, departments: [] })
    return accountApi.departments().then(d => setDialog({ budget: null, departments: d }), e => setDepError(e.message))
  }
  const columns = [
    { key: 'name', label: 'Department', sortable: true },
    { key: 'limit_usd', label: 'Limit', align: 'right', render: b => money(b.limit_usd) },
    { key: 'spent', label: 'Spent', align: 'right', render: b => money(b.st.spent_usd) },
    { key: 'headroom', label: 'Headroom', align: 'right', render: b => money(b.st.headroom_usd) },
    { key: 'allocatable', label: 'Left for workspaces', align: 'right', render: b => money(b.st.allocatable_usd) },
    { key: 'state', label: 'State', render: b => <StatusBadge status={b.st.level === 'bad' ? 'error' : b.st.level === 'warn' ? 'warning' : 'ok'} label={String(b.st.word || '').replace('Department budget: ', '')} /> },
    { key: '_a', label: '', align: 'right', render: b => (
      <span className="flex justify-end gap-3">
        <button type="button" className={LINK_BTN} aria-label={`Edit the department budget of ${b.name}`} onClick={() => open(b)}>Edit</button>
        <button type="button" className={DANGER_BTN} aria-label={`Remove the department budget of ${b.name}`} onClick={() => setRemoving(b)}>Remove</button>
      </span>) },
  ]
  return (
    <div className="space-y-3" data-testid="account-cost-department-budgets">
      <h3 className="text-sm font-semibold text-gray-200">Department budgets</h3>
      <Status text={msg} />
      {depError && <Alert>{depError}</Alert>}
      <DataTable testid="department-budgets-table" columns={columns} rows={rows} rowKey="department_id" loading={loading} error={error}
        defaultSort={{ key: 'name', dir: 'asc' }}
        empty={{ title: 'No department budgets', body: 'Workspaces are budgeted one by one.' }}
        actions={<button type="button" className={BTN} onClick={() => open(null)}>+ Set department budget</button>} />
      {dialog && (
        <DepartmentBudgetDialog budget={dialog.budget} departments={dialog.departments} options={data && data.options}
          onClose={out => { setDialog(null); if (out) { setMsg(applied(out, 'Department budget saved')); reload() } }} />
      )}
      {removing && (
        <ConfirmDialog title="Remove department budget" danger confirmLabel="Remove"
          body={<>Remove the budget of the department <b>{removing.name}</b>? Its workspaces keep their own budgets.</>}
          onConfirm={() => accountApi.deleteDepartmentBudget(removing.department_id)}
          onClose={out => { setRemoving(null); if (out) { setMsg(applied(out, 'Department budget removed')); reload() } }} />
      )}
    </div>
  )
}

function applied(out, what) {
  const s = out && Number(out.applies_within_s)
  return s ? `${what}; applies on every proxy within ${s} s` : what
}

function Budgets() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.budgets(), [])
  const [dialog, setDialog] = useState(null)  // {budget?} once the workspaces are read
  const [removing, setRemoving] = useState(null)
  const [msg, setMsg] = useState('')
  const [wsError, setWsError] = useState('')
  const rows = ((data && data.budgets) || []).map(b => {
    const status = b.budget_status && typeof b.budget_status === 'object' ? b.budget_status : null
    return { ...b, name: b.name || b.workspace_id, archived: b.workspace_status === 'archived', budgetStatus: status,
      badge: budgetBadge(status), spentMicros: status ? status.spent_micros : null,
      forecastMicros: status ? status.forecast_micros : null }
  })
  const open = budget => {
    setWsError('')
    if (budget) return setDialog({ budget, workspaces: [] })
    return accountApi.workspaces().then(w => setDialog({ budget: null, workspaces: w }), e => setWsError(e.message))
  }
  const columns = [
    { key: 'name', label: 'Workspace', sortable: true, render: b => (
      <span className="flex items-center gap-2">
        <Link className="text-cyan-300 hover:underline" to={`/account/cost/w/${b.workspace_id}`}>{b.name}</Link>
        {b.archived && <StatusBadge status="archived" />}
      </span>) },
    { key: 'limit_usd', label: 'Limit', align: 'right', render: b => money(b.limit_usd) },
    { key: 'warn_pct', label: 'Warn at', sortable: true, align: 'right', render: b => `${b.warn_pct}%` },
    { key: 'enforce', label: 'At the limit', sortable: true, render: b => (b.enforce === 'block'
      ? <span className="text-red-300" title={boundLine()}>block</span> : 'warn') },
    { key: 'used', label: 'Used', render: b => <UsedBar badge={b.badge} /> },
    { key: 'spentMicros', label: 'Spent', align: 'right', render: b => money(b.spentMicros, 'micros') },
    { key: 'forecastMicros', label: 'Forecast', align: 'right', render: b => money(b.forecastMicros, 'micros') },
    { key: 'reason', label: 'State', render: b => (
      <span className="text-gray-400">{reasonText(b.budgetStatus && b.budgetStatus.reason)}</span>) },
    { key: 'updated_at', label: 'Changed', sortable: true, render: b => (
      <span title={b.updated_by ? `by ${b.updated_by}` : undefined}>{day(b.updated_at)}</span>) },
    { key: '_a', label: '', align: 'right', render: b => (
      <span className="flex justify-end gap-3">
        {!b.archived && (
          <button type="button" className={LINK_BTN} aria-label={`Edit the budget of ${b.name}`} onClick={() => open(b)}>Edit</button>)}
        <button type="button" className={DANGER_BTN} aria-label={`Remove the budget of ${b.name}`}
          onClick={() => setRemoving(b)}>Remove</button>
      </span>) },
  ]
  return (
    <div className="space-y-3" data-testid="account-cost-budgets">
      <Status text={msg} />
      {wsError && <Alert>{wsError}</Alert>}
      <DataTable testid="budgets-table" columns={columns} rows={rows} rowKey="workspace_id" loading={loading} error={error}
        search={{ placeholder: 'Search budgets…', fields: ['name', 'workspace_id'] }}
        defaultSort={{ key: 'name', dir: 'asc' }}
        empty={{ title: 'No budgets', body: 'A workspace without a budget is never warned or refused for its spend.' }}
        actions={<button type="button" className={BTN} onClick={() => open(null)}>+ Set budget</button>} />
      <DepartmentBudgets />
      {dialog && (
        <BudgetDialog budget={dialog.budget} workspaces={dialog.workspaces}
          onClose={out => { setDialog(null); if (out) { setMsg(applied(out, 'Budget saved')); reload() } }} />
      )}
      {removing && (
        <ConfirmDialog title="Remove budget" danger confirmLabel="Remove"
          body={<>Remove the budget of <b>{removing.name}</b>? Its requests are no longer warned or refused for spend;
            its spend is still recorded.</>}
          onConfirm={() => accountApi.deleteBudget(removing.workspace_id)}
          onClose={out => { setRemoving(null); if (out) { setMsg(applied(out, 'Budget removed')); reload() } }} />
      )}
    </div>
  )
}

// ---- Reconciliation (C3 R3 gateways): AQ's figures against the gateway's own, per gateway and direction. The verdict,
// the totals and the classes are the server's (cc_rules::reconcile); this page only shows them.

function ClassCounts({ row }) {
  const shown = row.classes.filter(c => c.count > 0)
  return (
    <span className="flex flex-wrap gap-x-3 gap-y-0.5" data-testid="class-counts">
      {shown.length === 0 ? <span className="text-gray-600">no discrepancies</span>
        : shown.map(c => <span key={c.cls} title={CLASS_HELP[c.cls]} className="text-gray-300">{c.label} <b className="font-mono">{count(c.count)}</b></span>)}
    </span>
  )
}

// The newest window of one direction: AQ $ vs gateway $, the diff, the verdict, class counts and outside AQ apart.
function DirectionCard({ direction, run, gw }) {
  if (!run) {
    return (
      <div className="glass-card p-3" data-testid={`recon-${direction}`}>
        <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{direction}</div>
        <p className="text-xs text-gray-500 mt-2">No window reconciled in this range yet.</p>
      </div>)
  }
  const r = runRow(run, gw)
  return (
    <div className="glass-card p-3 space-y-2" data-testid={`recon-${direction}`} data-verdict={run.verdict}>
      <div className="flex items-center justify-between">
        <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{direction} · {r.window}</div>
        <StatusBadge status={r.badge.status} label={r.badge.label} />
      </div>
      <div className="grid grid-cols-3 gap-2 text-xs font-mono">
        <div><div className="text-[10px] text-gray-500">AQ</div><div className="text-white" data-testid="recon-cc">{r.ccUsd}</div></div>
        <div><div className="text-[10px] text-gray-500">Gateway</div><div className="text-white" data-testid="recon-gw">{r.gwUsd}</div></div>
        <div><div className="text-[10px] text-gray-500">Difference</div><div className="text-white" data-testid="recon-diff">{r.diff}</div></div>
      </div>
      <p className="text-[11px] text-gray-500">{count(r.matched)} matched · {count(r.unmatchedCc)} only in AQ · {count(r.unmatchedGw)} only at the gateway</p>
      <ClassCounts row={r} />
      <p className="text-[11px] text-gray-500" data-testid="outside-cc" title={CLASS_HELP.outside_cc}>
        {CLASS_LABELS.outside_cc}: <b className="font-mono text-gray-300">{count(r.outsideCc)}</b> gateway rows (not through AQ; not a failure)
      </p>
    </div>
  )
}

// Follows an on-demand reconcile: POST answers 202 with a job; GET shows it until it is no longer running.
function useReconcile(gatewayId, onDone) {
  const [job, setJob] = useState(null)
  const [err, setErr] = useState('')
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const follow = async () => {
    for (let i = 0; i < 150 && alive.current; i += 1) {
      await new Promise(r => setTimeout(r, i === 0 ? 800 : 2000))
      if (!alive.current) return
      let j
      try { j = await accountApi.reconcileStatus(gatewayId) } catch (e) {
        if (!isScopeChange(e)) setErr(reconcileError(e))
        return
      }
      setJob(j)
      if (jobFinished(j)) { onDone(); return }
    }
  }
  const start = async () => {
    setErr('')
    try {
      setJob(await accountApi.reconcileGateway(gatewayId))
    } catch (e) {
      if (isScopeChange(e)) return
      if (e.status === 409 && e.message === 'reconcile_running') setJob({ status: 'running' })
      else { setErr(reconcileError(e)); return }
    }
    follow()
  }
  return { job, err, start, running: !!job && !jobFinished(job) }
}

function Discrepancies({ gatewayId, win }) {
  const [{ data, loading, error }] = useLoad(() => accountApi.gatewayReconciliation(gatewayId, win), [gatewayId, win])
  const rows = discrepancyRows(data && data.runs)
  const columns = [
    { key: 'label', label: 'Class', sortable: true, render: r => <span title={CLASS_HELP[r.class]}>{r.label}</span> },
    { key: 'direction', label: 'Direction', sortable: true },
    { key: 'window', label: 'Window' },
    { key: 'requestId', label: 'AQ request', render: r => <span className="font-mono text-[11px]">{r.requestId}</span> },
    { key: 'gwId', label: 'Gateway row', render: r => <span className="font-mono text-[11px]">{r.gwId}</span> },
    { key: 'ccUsd', label: 'AQ', align: 'right' },
    { key: 'gwUsd', label: 'Gateway', align: 'right' },
  ]
  return (
    <DataTable testid="discrepancy-table" columns={columns} rows={rows} rowKey="key" loading={loading} error={error} pageSize={10}
      empty={{ title: 'No discrepancies', body: 'Every matched request in this window agrees within tolerance. When there are some, the largest differences are listed first.' }} />
  )
}

function GatewayRecon({ gw, win, reload }) {
  const [showDisc, setShowDisc] = useState(false)
  const rec = useReconcile(gw.gateway_id, reload)
  const cards = directionCards(gw)
  const rows = (gw.runs || []).map(r => runRow(r, gw))
  const columns = [
    { key: 'window', label: 'Window', render: r => <span className="font-mono text-[11px]">{r.window}</span> },
    { key: 'direction', label: 'Direction' },
    { key: 'ccUsd', label: 'AQ', align: 'right' },
    { key: 'gwUsd', label: 'Gateway', align: 'right' },
    { key: 'diff', label: 'Diff', align: 'right' },
    { key: 'badge', label: 'Verdict', render: r => <StatusBadge status={r.badge.status} label={r.badge.label} /> },
    { key: 'classes', label: 'Classes', render: r => <ClassCounts row={r} /> },
    { key: 'outsideCc', label: 'Outside AQ', align: 'right', render: r => count(r.outsideCc) },
  ]
  return (
    <div className="space-y-3" data-testid="recon-gateway" data-gateway={gw.gateway_id}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-gray-200">{gw.name} <span className="text-xs text-gray-500 font-normal">{kindLabel(gw.kind)}</span></h2>
        <button type="button" className={BTN} onClick={rec.start} disabled={rec.running || !(gw.outbound || gw.inbound)}
          data-testid="reconcile-now">{rec.running ? 'Reconciling…' : 'Reconcile now'}</button>
      </div>
      {rec.job && <p className="text-xs text-gray-300" role="status" data-testid="reconcile-job">{jobText(rec.job)}</p>}
      {rec.err && <Alert>{rec.err}</Alert>}
      {truncatedNote(gw) && <p className="text-xs text-amber-300" role="note" data-testid="recon-truncated">{truncatedNote(gw)}</p>}
      {cards.length === 0
        ? <p className="text-xs text-gray-500">Neither direction is on, and no past windows are in this range.</p>
        : <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">{cards.map(c => <DirectionCard key={c.direction} gw={gw} {...c} />)}</div>}
      {rows.length > 0 && <DataTable testid="recon-runs" columns={columns} rows={rows} rowKey="key" pageSize={10} />}
      <div>
        <button type="button" className={LINK_BTN} onClick={() => setShowDisc(s => !s)} data-testid="discrepancies-toggle">
          {showDisc ? 'Hide discrepancies' : 'Show discrepancies'}
        </button>
        {showDisc && <div className="mt-2"><Discrepancies gatewayId={gw.gateway_id} win={win} /></div>}
      </div>
    </div>
  )
}

function Reconciliation() {
  const [win, setWin] = useCostWindow()
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.reconciliation(win), [win])
  const gateways = (data && data.gateways) || []
  return (
    <div className="space-y-4" data-testid="account-cost-reconciliation">
      <div className="flex items-center justify-between gap-2">
        <p className="text-[11px] text-gray-500 flex items-center gap-2">
          AQ spend against each gateway&apos;s own figures.
          <InfoTip label="About reconciliation">AQ&apos;s priced spend for each gateway&apos;s traffic against the gateway&apos;s own figures. OK is within 1% with at least 99%
          of rows matched on each side. Gateway cache hits and unpriced models are left out of the totals; traffic made with a key
          that is not AQ&apos;s is counted apart as outside AQ and is not a failure.</InfoTip>
        </p>
        <WindowPicker value={win} onChange={setWin} />
      </div>
      {error && <Alert>{error}</Alert>}
      {loading && !data && <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>}
      {data && gateways.length === 0 && (
        <p className="text-xs text-gray-500" data-testid="recon-empty">
          No gateways are registered. <Link className="text-cyan-300 hover:underline" to="/account/gateways">Add one in Account › Gateways.</Link>
        </p>)}
      {gateways.map(gw => <GatewayRecon key={gw.gateway_id} gw={gw} win={win} reload={reload} />)}
    </div>
  )
}

function Settings() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.costSettings(), [])
  const [changing, setChanging] = useState(null)
  const [msg, setMsg] = useState('')
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const current = data && data.cost_rules_fail
  const opt = (value, label) => (
    <label className="flex items-center gap-2 text-xs text-gray-300 cursor-pointer">
      <input type="radio" name="cost_rules_fail" value={value} checked={current === value}
        onChange={() => { if (current !== value) setChanging(value) }} />
      <span>{label}</span>
    </label>
  )
  return (
    <div className="space-y-3" data-testid="account-cost-settings">
      <Status text={msg} />
      <h2 className="text-sm font-semibold text-gray-300">When spend is unknown</h2>
      <div className="flex gap-6" role="radiogroup" aria-label="When spend is unknown">
        {opt('open', 'Fail open')}
        {opt('closed', 'Fail closed')}
      </div>
      <p className="text-xs text-gray-400" data-testid="cost-fail-line">{failLine(current)}</p>
      {data && data.updated_by && (
        <p className="text-[11px] text-gray-600">Changed {when(data.updated_at)} by {data.updated_by}</p>
      )}
      {changing && (
        <ConfirmDialog title="Change the fail mode" danger={changing === 'closed'}
          confirmLabel={changing === 'closed' ? 'Fail closed' : 'Fail open'} body={failLine(changing)}
          onConfirm={() => accountApi.putCostSettings(changing)}
          onClose={out => {
            setChanging(null)
            if (out) { setMsg(applied(out, out.changed === false ? 'Unchanged' : 'Fail mode changed')); reload() }
          }} />
      )}
    </div>
  )
}

function CostConsole() {
  const { tab } = useParams()
  const [params] = useSearchParams()
  const q = params.toString()
  const tabs = TABS.map(([id, label]) => ({ id, label, render: () => {
    if (id === 'budgets') return <Budgets />
    if (id === 'reconciliation') return <Reconciliation />
    if (id === 'settings') return <Settings />
    return <Suspense fallback={<Overview />}><AccountCostOverview /></Suspense>
  } }))
  return <div className="space-y-3"><LookingFromTree /><DetailPage testid="account-cost" title="Cost" tabs={tabs} tab={tab || 'overview'}
    tabTo={id => `/account/cost/${id}${id === 'overview' && q ? `?${q}` : ''}`} /></div>
}

export default function Cost() {
  return <AccountGate><CostConsole /></AccountGate>
}
