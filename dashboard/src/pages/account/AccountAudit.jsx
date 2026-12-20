import DataTable from '../../components/ds/DataTable'
import useLoad from '../../components/ds/useLoad'
import { useSearchParams } from 'react-router-dom'
import { accountApi, r1Api, auditorApi } from '../../workspaceApi'
import { AccountGate, PageHeader } from './common'
import { useStore } from '../../store'
import useMyScopes from '../../components/ds/useMyScopes'
import { usePeopleLevels } from '../../components/ds/LevelChip'
import { RowChips, RowScopeFilters, useScopeFilter } from '../../components/ds/ScopeFilters'
import { filterActive, levelsQuery, rowSortText } from '../../ds/scopeFilter'
import { AUDIT_TABS, pickAuditTab, configRows, wouldDenyRows, evidenceRows } from '../../ds/auditorViews'

function Attribution() {
  const [{ data, loading, error }] = useLoad(() => Promise.all([accountApi.attribution(), accountApi.workspaces().catch(() => [])]), [])
  const [totals, wss] = data || [[], []]
  const name = new Map(wss.map(w => [w.id, w.name]))
  const rows = totals.map((t, i) => ({ ...t, i, workspace_name: t.workspace ? (name.get(t.workspace) || t.workspace) : '—' }))
  return (
    <section className="space-y-2" data-testid="attribution">
      <h2 className="text-sm font-bold text-gray-200">Proxy requests by outcome, last 7 days</h2>
      <DataTable rows={rows} rowKey="i" loading={loading} error={error} columns={[
        { key: 'outcome', label: 'Outcome', sortable: true, render: t => <span className="font-mono">{t.outcome}</span> },
        { key: 'workspace_name', label: 'Workspace', sortable: true },
        { key: 'count', label: 'Requests', sortable: true, align: 'right', render: t => Number(t.count || 0).toLocaleString() }]}
        defaultSort={{ key: 'count', dir: 'desc' }} empty={{ title: 'No proxy requests recorded in the last 7 days' }} />
    </section>
  )
}

// The audit log with the workspace and department each entry is about (its resource is the workspace, one of its
// applications or the department; anything else says None). The filter is the server's (Rust view_scopes.row_scopes).
function Log() {
  const { filter, set: setScope } = useScopeFilter()
  const levels = usePeopleLevels()
  const q = levelsQuery(filter)
  const [{ data, loading, error }] = useLoad(() => r1Api.audit(500, q ? `${q}&scopes=1` : '?scopes=1'), [q])
  const rows = (data || []).map(a => ({ ...a, workspaceText: rowSortText(a.scope, 'workspace'), departmentText: rowSortText(a.scope, 'department') }))
  return (
    <section className="space-y-2" data-testid="audit-log">
      <h2 className="text-sm font-bold text-gray-200">Audit log</h2>
      <RowScopeFilters options={levels && levels.options} loading={!levels} filter={filter} onChange={setScope} dimensions={['workspace', 'department']} noun="audit entries" />
      <DataTable rows={data ? rows : data} loading={loading} error={error} columns={[
        { key: 'timestamp', label: 'When', sortable: true },
        { key: 'actor', label: 'Who', sortable: true },
        { key: 'action', label: 'Action', sortable: true, render: a => <span className="font-mono">{a.action}</span> },
        { key: 'workspaceText', label: 'Workspace', sortable: true, render: a => <RowChips scope={a.scope} dimension="workspace" /> },
        { key: 'departmentText', label: 'Department', sortable: true, render: a => <RowChips scope={a.scope} dimension="department" /> },
        { key: 'detail', label: 'Detail' }]}
        search={{ placeholder: 'Search the audit log…', fields: ['actor', 'action', 'detail', 'workspaceText', 'departmentText'] }}
        defaultSort={{ key: 'timestamp', dir: 'desc' }}
        empty={filterActive(filter) ? { title: 'No audit entries match this filter', body: 'Entries are attributed by their resource: a workspace, one of its applications or a department. Clear the filter to see all.' } : { title: 'Nothing audited yet' }} />
    </section>
  )
}

// Audit > Decisions (E1b): configuration history, would-deny records and evaluation evidence, filtered by the server to
// the caller's audit scope (an org auditor: the organization; a department auditor: its departments).
function Decisions() {
  const [cfg] = useLoad(() => auditorApi.configHistory(200), [])
  const [wd] = useLoad(() => auditorApi.wouldDeny(7), [])
  const [ev] = useLoad(() => auditorApi.evaluationEvidence(30), [])
  const evidence = evidenceRows(ev.data)
  return (
    <div className="space-y-6" data-testid="audit-decisions">
      <section className="space-y-2"><h2 className="text-sm font-bold text-gray-200">Configuration history</h2>
        <DataTable rows={configRows(cfg.data)} loading={cfg.loading} error={cfg.error} columns={[
          { key: 'at', label: 'When', sortable: true }, { key: 'actor', label: 'Who', sortable: true },
          { key: 'action', label: 'Change', sortable: true, render: r => <span className="font-mono">{r.action}</span> },
          { key: 'resource', label: 'Resource' }]} defaultSort={{ key: 'at', dir: 'desc' }} empty={{ title: 'No configuration changes in your scope' }} />
      </section>
      <section className="space-y-2"><h2 className="text-sm font-bold text-gray-200">Would deny, last 7 days</h2>
        <DataTable rows={wouldDenyRows(wd.data)} rowKey="key" loading={wd.loading} error={wd.error} columns={[
          { key: 'workspace', label: 'Workspace', sortable: true }, { key: 'application', label: 'Application', sortable: true },
          { key: 'tool', label: 'Tool', sortable: true }, { key: 'reason', label: 'Reason' },
          { key: 'count', label: 'Calls', sortable: true, align: 'right' }]} defaultSort={{ key: 'count', dir: 'desc' }}
          empty={{ title: 'No would-deny records in your scope' }} />
      </section>
      <section className="space-y-2"><h2 className="text-sm font-bold text-gray-200">Evaluation evidence, last 30 days</h2>
        {evidence === null && !ev.loading ? <p className="text-xs text-gray-400">Evaluation runs are not recorded on this server.</p> :
          <DataTable rows={evidence || []} rowKey="key" loading={ev.loading} error={ev.error} columns={[
            { key: 'workspace', label: 'Workspace', sortable: true }, { key: 'status', label: 'Status', sortable: true },
            { key: 'runs', label: 'Runs', sortable: true, align: 'right' }, { key: 'lastFinished', label: 'Last finished' }]}
            empty={{ title: 'No evaluation runs in your scope' }} />}
      </section>
    </div>
  )
}

function Tabs({ tab, onPick }) {
  return <div role="tablist" className="flex gap-2" data-testid="audit-tabs">{AUDIT_TABS.map(t => <button key={t.id} role="tab"
    aria-selected={tab === t.id} className={`px-3 py-1 rounded text-sm ${tab === t.id ? 'bg-cyan-700 text-white' : 'text-gray-300'}`}
    onClick={() => onPick(t.id)}>{t.label}</button>)}</div>
}

export default function AccountAudit() {
  const user = useStore(state => state.user)
  const scopes = useMyScopes(user?.role !== 'admin')
  const [params, setParams] = useSearchParams()
  const tab = pickAuditTab(params.get('tab'))
  const pick = id => { const p = new URLSearchParams(params); p.set('tab', id); setParams(p, { replace: true }) }
  const auditor = user?.role !== 'admin' && (!!scopes?.auditor?.org || (scopes?.auditor?.departments || []).length > 0)
  if (auditor) {  // a delegated auditor: the server-scoped views only (the attribution totals are org admin)
    return <div className="space-y-6" data-testid="account-audit"><PageHeader title="Audit" /><Decisions /></div>
  }
  return (
    <AccountGate>
      <div className="space-y-6" data-testid="account-audit">
        <PageHeader title="Audit" />
        <Tabs tab={tab} onPick={pick} />
        {tab === 'decisions' ? <Decisions /> : <><Attribution /><Log /></>}
      </div>
    </AccountGate>
  )
}
