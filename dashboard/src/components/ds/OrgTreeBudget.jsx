import React, { useState } from 'react'
import { accountApi } from '../../workspaceApi'
import { usd } from '../../ds/orgTree'
import Alert from './Alert'
import EmptyState from './EmptyState'
import { StatusChip } from './OrgTreePanels'
import { HereChip, OpenLinks, WhyNote } from './OrgTreeSettings'
import { departmentBudgetBody, departmentBudgetLine } from '../../ds/scopeLadders'
import { reasonText } from '../../ds/cost'

// The Budget tab and the organization-level tabs (Connectors, Compliance). Same rule as the other tabs: the server's answer carries
// the value, its source and whether it may be changed; a control exists only when it may, and says why when it may not.

export function BudgetPanel({ data, node, onChanged }) {
  const cur = data.current || null
  const setting = (data.settings || [])[0] || {}
  const [limit, setLimit] = useState(cur && cur.limit_usd != null ? String(cur.limit_usd) : '')
  const [warn, setWarn] = useState(cur && cur.warn_pct ? String(cur.warn_pct) : '80')
  const [enforce, setEnforce] = useState((cur && cur.enforce) || 'warn')
  const [busy, setBusy] = useState(false)
  const [fail, setFail] = useState('')
  const [saved, setSaved] = useState('')
  const enforceOpts = (data.options && data.options.enforce) || []
  const run = async (fn, okText) => {
    setBusy(true); setFail(''); setSaved('')
    try { await fn(); setSaved(okText); onChanged() } catch (e) { setFail(e.message || 'The change was refused.') } finally { setBusy(false) }
  }
  const save = e => {
    e.preventDefault()
    const n = Number(limit)
    if (!(n > 0)) { setFail('Enter a limit above zero.'); return }
    run(() => accountApi.putBudget(node.id, { limit_usd: n.toFixed(2), warn_pct: Number(warn) || 80, enforce }), 'Budget saved.')
  }
  const d = data.derived
  const figures = cur ? [['Limit', usd(cur.limit_usd)], ['Spent this month', usd(cur.spent_usd)], ['Headroom', cur.headroom_usd == null ? '—' : usd(cur.headroom_usd)]] : []
  return (
    <div className="space-y-4" data-testid="org-tab-budget">
      {fail && <Alert tone="error" testid="org-budget-fail">{fail}</Alert>}
      {saved && <Alert tone="ok" testid="org-budget-saved">{saved}</Alert>}
      {node.kind === 'workspace' && cur && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2" data-testid="org-budget-figures">
          {figures.map(([k, v]) => (
            <div key={k} className="rounded-lg border border-white/10 px-3 py-2"><div className="cc-text-label text-gray-500">{k}</div><div className="text-lg font-semibold text-gray-100 tabular-nums">{v}</div></div>
          ))}
          <div className="flex items-center"><StatusChip status={cur.status} testid="org-budget-status" /></div>
        </div>
      )}
      {node.kind === 'workspace' && (
        <form onSubmit={save} className="space-y-2 rounded-lg border border-white/10 p-3" aria-label="Monthly budget">
          <div className="flex flex-wrap items-end gap-3">
            <label className="text-xs text-gray-400">Monthly limit (USD)
              <input type="number" min="0.01" step="0.01" value={limit} disabled={!setting.editable || busy} onChange={e => setLimit(e.target.value)} data-testid="org-budget-limit"
                className="mt-1 block w-36 bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm" />
            </label>
            <label className="text-xs text-gray-400">Warn at (%)
              <input type="number" min="1" max="100" value={warn} disabled={!setting.editable || busy} onChange={e => setWarn(e.target.value)}
                className="mt-1 block w-24 bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm" />
            </label>
            <label className="text-xs text-gray-400">When the limit is reached
              <select value={enforce} disabled={!setting.editable || busy} onChange={e => setEnforce(e.target.value)} data-testid="org-budget-enforce"
                className="mt-1 block bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm">
                {enforceOpts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
              </select>
            </label>
            {setting.editable && <button type="submit" disabled={busy} className="rounded border border-cyan-400/40 px-3 py-1.5 text-sm text-cyan-300 disabled:opacity-40" data-testid="org-budget-save">Save</button>}
            {setting.editable && cur && cur.limit_usd != null && <button type="button" disabled={busy} onClick={() => run(() => accountApi.deleteBudget(node.id), 'Budget removed.')} className="text-sm text-red-300 hover:underline" data-testid="org-budget-remove">Remove</button>}
          </div>
          {!setting.editable && <WhyNote why={setting.why} testid="org-budget-why" />}
        </form>
      )}
      {node.kind === 'department' && data.department_budget && (
        <DepartmentBudgetForm budget={data.department_budget} node={node} onChanged={onChanged} />
      )}
      {node.kind !== 'workspace' && d && (
        <div className="space-y-2" data-testid="org-budget-derived">
          <p className="text-sm text-gray-300">Derived from the workspaces below: the sum of their limits is <strong>{usd(d.limit_usd)}</strong>, spend this month {usd(d.spent_usd)}.
            {d.unbudgeted > 0 ? ` ${d.unbudgeted} without a budget.` : ''}</p>
          <StatusChip status={d.status} testid="org-budget-status" />
          <WhyNote why={setting.why} testid="org-budget-why" />
        </div>
      )}
      {node.kind !== 'workspace' && (data.children || []).length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-white/10">
          <table className="w-full text-sm">
            <caption className="sr-only">Budgets of the workspaces in {node.name}</caption>
            <thead className="text-left text-xs text-gray-500"><tr><th scope="col" className="px-3 py-2">Workspace</th><th scope="col" className="px-3 py-2">Limit</th><th scope="col" className="px-3 py-2">Spent</th><th scope="col" className="px-3 py-2">Status</th></tr></thead>
            <tbody className="divide-y divide-white/5">
              {data.children.map(c => (
                <tr key={c.id}><td className="px-3 py-2 text-gray-200">{c.name}</td><td className="px-3 py-2 tabular-nums">{usd(c.limit_usd)}</td><td className="px-3 py-2 tabular-nums">{usd(c.spent_usd)}</td><td className="px-3 py-2"><StatusChip status={c.status} /></td></tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {data.children_total > (data.children || []).length && <p className="text-xs text-gray-500">Showing {data.children.length} of {data.children_total}.</p>}
      <ModelsTable models={data.models} node={node} />
      <OpenLinks links={data.links} />
    </div>
  )
}

/** The budget of a department: it caps the spend of its workspaces together. The figures (spent, headroom, what can still be given
 *  to workspaces) and whether the viewer may change it come from the server; only an organization admin gets the form. */
export function DepartmentBudgetForm({ budget, node, onChanged }) {
  const [limit, setLimit] = useState(budget.has_budget && budget.limit_usd != null ? String(budget.limit_usd) : '')
  const [warn, setWarn] = useState(String(budget.warn_pct || 80))
  const [enforce, setEnforce] = useState(budget.enforce || 'warn')
  const [busy, setBusy] = useState(false)
  const [fail, setFail] = useState('')
  const [saved, setSaved] = useState('')
  const enforceOpts = (budget.options && budget.options.enforce) || []
  const run = async (fn, okText) => {
    setBusy(true); setFail(''); setSaved('')
    try { await fn(); setSaved(okText); onChanged() } catch (e) { setFail(reasonText(e && e.message) || 'The change was refused.') } finally { setBusy(false) }
  }
  const save = e => {
    e.preventDefault()
    const r = departmentBudgetBody({ limit, warn, enforce })
    if (r.problem) { setFail(r.problem); return }
    run(() => accountApi.putDepartmentBudget(node.id, r.body), 'Department budget saved.')
  }
  const editable = !!budget.editable
  const figures = budget.has_budget
    ? [['Limit', usd(budget.limit_usd)], ['Spent this month', usd(budget.spent_usd)], ['Headroom', usd(budget.headroom_usd)], ['Left for workspaces', usd(budget.allocatable_usd)]]
    : []
  return (
    <section className="space-y-3 rounded-lg border border-white/10 p-3" aria-label={`Department budget of ${node.name}`} data-testid="org-department-budget">
      <h3 className="text-sm font-semibold text-gray-200">Department budget</h3>
      <p className="text-xs text-gray-400" data-testid="org-department-budget-line">{departmentBudgetLine(budget)}</p>
      {fail && <Alert tone="error" testid="org-department-budget-fail">{fail}</Alert>}
      {saved && <Alert tone="ok" testid="org-department-budget-saved">{saved}</Alert>}
      {figures.length > 0 && (
        <div className="grid grid-cols-2 sm:grid-cols-5 gap-2" data-testid="org-department-budget-figures">
          {figures.map(([k, v]) => (
            <div key={k} className="rounded-lg border border-white/10 px-3 py-2"><div className="cc-text-label text-gray-500">{k}</div><div className="text-lg font-semibold text-gray-100 tabular-nums">{v}</div></div>
          ))}
          <div className="flex items-center"><StatusChip status={{ level: budget.level, word: budget.word, rule: '' }} testid="org-department-budget-status" /></div>
        </div>
      )}
      {budget.over_allocated && <Alert tone="warn" testid="org-department-budget-over">The workspace limits below add up to more than this budget.</Alert>}
      <form onSubmit={save} className="flex flex-wrap items-end gap-3" aria-label="Department monthly budget">
        <label className="text-xs text-gray-400">Monthly limit (USD)
          <input type="number" min="0.01" step="0.01" value={limit} disabled={!editable || busy} onChange={e => setLimit(e.target.value)} data-testid="org-department-budget-limit"
            className="mt-1 block w-36 bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm" />
        </label>
        <label className="text-xs text-gray-400">Warn at (%)
          <input type="number" min="1" max="100" value={warn} disabled={!editable || busy} onChange={e => setWarn(e.target.value)}
            className="mt-1 block w-24 bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm" />
        </label>
        <label className="text-xs text-gray-400">When the limit is reached
          <select value={enforce} disabled={!editable || busy} onChange={e => setEnforce(e.target.value)} data-testid="org-department-budget-enforce"
            className="mt-1 block bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm">
            {enforceOpts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        </label>
        {editable && <button type="submit" disabled={busy} className="rounded border border-cyan-400/40 px-3 py-1.5 text-sm text-cyan-300 disabled:opacity-40" data-testid="org-department-budget-save">Save</button>}
        {editable && budget.has_budget && <button type="button" disabled={busy} onClick={() => run(() => accountApi.deleteDepartmentBudget(node.id), 'Department budget removed.')} className="text-sm text-red-300 hover:underline" data-testid="org-department-budget-remove">Remove</button>}
      </form>
      {!editable && <WhyNote why={budget.why} testid="org-department-budget-why" />}
    </section>
  )
}

/** Cost tab: spend, budget and models of THIS node. Org: org-wide with the departments underneath; department: the sum of its workspaces
 *  with each listed; workspace: its own figures and the budget editor. The budget editor is the former Budget tab. */
export function CostPanel({ data, node, onChanged }) {
  const deps = data.departments || []
  return (
    <div className="space-y-4" data-testid="org-tab-cost">
      {deps.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-white/10" data-testid="org-cost-departments">
          <table className="w-full text-sm">
            <caption className="sr-only">Spend and budgets of the departments in {node.name}</caption>
            <thead className="text-left text-xs text-gray-500"><tr><th scope="col" className="px-3 py-2">Department</th><th scope="col" className="px-3 py-2">Workspaces</th><th scope="col" className="px-3 py-2">Limit (sum)</th><th scope="col" className="px-3 py-2">Department budget</th><th scope="col" className="px-3 py-2">Spent this month</th><th scope="col" className="px-3 py-2">Status</th></tr></thead>
            <tbody className="divide-y divide-white/5">
              {deps.map(d => (
                <tr key={d.id}><td className="px-3 py-2 text-gray-200">{d.name}</td><td className="px-3 py-2 tabular-nums">{d.workspaces}</td><td className="px-3 py-2 tabular-nums">{usd(d.limit_usd)}</td><td className="px-3 py-2 tabular-nums">{usd(d.department_limit_usd)}</td><td className="px-3 py-2 tabular-nums">{usd(d.spent_usd)}</td><td className="px-3 py-2"><StatusChip status={d.status} /></td></tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <BudgetPanel data={data} node={node} onChanged={onChanged} />
    </div>
  )
}

function ModelsTable({ models, node }) {
  if (!models) return null
  const rows = models.rows || []
  return (
    <div className="space-y-1" data-testid="org-cost-models">
      <h3 className="text-xs font-semibold text-gray-400">Models this month in {node.name}</h3>
      {rows.length === 0 ? <p className="text-xs text-gray-500">No model spend recorded this month.</p> : (
        <div className="overflow-x-auto rounded-lg border border-white/10">
          <table className="w-full text-sm">
            <caption className="sr-only">Spend by model in {node.name}</caption>
            <thead className="text-left text-xs text-gray-500"><tr><th scope="col" className="px-3 py-2">Model</th><th scope="col" className="px-3 py-2">Requests</th><th scope="col" className="px-3 py-2">Spend</th></tr></thead>
            <tbody className="divide-y divide-white/5">
              {rows.map(m => <tr key={m.model}><td className="px-3 py-2 text-gray-200">{m.model}</td><td className="px-3 py-2 tabular-nums">{m.requests}</td><td className="px-3 py-2 tabular-nums">{usd(m.cost_usd)}</td></tr>)}
            </tbody>
          </table>
        </div>
      )}
      {models.total > rows.length && <p className="text-xs text-gray-500">Showing {rows.length} of {models.total} models.</p>}
      {models.note && <p className="text-xs text-gray-500" role="note">{models.note}</p>}
    </div>
  )
}

// Connectors and Compliance: organization-level, so below the organization they are shown, never editable, with the reason.
export function OrgLevelPanel({ data, node, noun }) {
  const rows = data.rows || []
  if (!rows.length) {
    return <div data-testid="org-level-empty"><EmptyState testid="org-level-empty-state" title={`No ${noun} are set up`} body={`These are set for the whole organization.`} action={(data.links || [])[0]} /></div>
  }
  return (
    <div className="space-y-3" data-testid={`org-tab-${data.key || 'level'}`}>
      {data.why && <p className="text-xs text-gray-400" role="note" data-testid="org-level-why">{data.why}</p>}
      {data.note && <p className="text-xs text-gray-500">{data.note}</p>}
      <ul className="divide-y divide-white/5 rounded-lg border border-white/10" aria-label={`${noun} at ${node.name}`}>
        {rows.map(r => (
          <li key={r.id} className="space-y-1 px-3 py-2 text-sm" data-testid={`org-level-${r.id}`}>
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-gray-200">{r.name}</span>
              <span className="text-gray-400">{r.value}</span>
              <HereChip here={r.here} source={r.source} />
              {r.status && <span className="text-xs text-gray-500">{r.status}</span>}
              {r.readiness_pct != null && <span className="text-xs text-gray-400">{r.readiness_pct}% ready</span>}
            </div>
            {(r.mapped_here || []).length > 0 && <p className="text-xs text-gray-500">Mirrors into: {r.mapped_here.map(m => m.name).join(', ')}</p>}
            {r.why && <p className="text-xs text-gray-500">{r.why}</p>}
          </li>
        ))}
      </ul>
      <OpenLinks links={data.links} />
    </div>
  )
}
