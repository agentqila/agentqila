import { useState } from 'react'
import Alert from '../../components/ds/Alert'
import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import useScopedList from '../../components/ds/useScopedList'
import { RowChips, RowScopeFilters, useScopeFilter } from '../../components/ds/ScopeFilters'
import { filterActive, rowSortText } from '../../ds/scopeFilter'
import { EnumSelect } from '../../components/ds/ChoiceInputs'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { choiceRows } from '../../ds/enumOptions'
import { AccountGate, PageHeader } from './common'
import { MAX_MB, PRESENCE_NOTE, badgeOf, fmtDiff, fmtInt, fmtPct, fmtUsd, sourceLine, summaryLine, visibleRows } from '../../ds/reconcileView'

// Account > Reconciliation: import a provider usage export (a file you downloaded; nothing is fetched) and compare it, per day
// and per model, with the provider-reported usage the proxy recorded. The provider list, the thresholds and every status come
// from the server (decided in Rust). Admins only: the API answers 403 to anyone else.
export default function Reconciliation() {
  const [{ data: schema }] = useLoad(() => accountApi.reconcileSchema(), [])
  const [{ data: imports, loading, error }, reloadImports] = useLoad(() => accountApi.reconcileImports(), [])
  const [provider, setProvider] = useState('')
  const [file, setFile] = useState(null)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState(null)
  const [selected, setSelected] = useState('')
  const [showAll, setShowAll] = useState(false)
  const { filter, set: setScope } = useScopeFilter()
  const { data: report, loading: reportLoading, error: reportError, settling: reportSettling } = useScopedList(
    query => (selected ? accountApi.reconcileReport(selected, query) : Promise.resolve(null)), filter, [selected])
  const split = report && report.by_workspace
  const providers = (schema && schema.providers) || []
  const rows = choiceRows(providers.map(p => ({ value: p.id, label: p.label })), provider, [{ value: '', label: 'Choose the provider…' }])
  const tooBig = file && schema && file.size > schema.max_file_bytes

  const upload = async () => {
    if (!provider || !file || tooBig) return
    setBusy(true)
    setNote(null)
    try {
      const text = await file.text()
      const out = await accountApi.reconcileImport({ provider, filename: file.name, text })
      setNote({ tone: 'ok', text: `Imported ${out.rows} day and model rows (${out.period_start} to ${out.period_end}).` })
      setFile(null)
      setSelected(out.import_id)
      reloadImports()
    } catch (e) {
      setNote({ tone: 'error', text: e && e.message ? e.message : 'The import failed.' })
    } finally {
      setBusy(false)
    }
  }

  const importColumns = [
    { key: 'imported_at', label: 'Updated', sortable: true, render: r => (r.last_pulled_at || r.imported_at || '').replace('T', ' ').slice(0, 16) },
    { key: 'source', label: 'How', sortable: true, render: r => sourceLine(r) },
    { key: 'provider', label: 'Provider', sortable: true },
    { key: 'file_name', label: 'File', sortable: true, render: r => (r.source === 'pulled' ? 'Standing import, replaced on each pull' : r.file_name) },
    { key: 'period_start', label: 'Period', render: r => `${r.period_start || ''} to ${r.period_end || ''}` },
    { key: 'row_count', label: 'Rows', align: 'right', render: r => fmtInt(r.row_count) },
    { key: 'open', label: '', render: r => <button type="button" className={BTN} data-testid={`reconcile-open-${r.import_id}`} onClick={() => setSelected(r.import_id)}>Compare</button> },
  ]
  const tokens = report && report.compared && report.compared.tokens
  const cost = report && report.compared && report.compared.cost
  const reportColumns = [
    { key: 'status', label: 'Status', render: r => <StatusBadge status={badgeOf(r.status).status} label={badgeOf(r.status).label} /> },
    { key: 'day', label: 'Day', sortable: true },
    { key: 'model', label: 'Model', sortable: true, render: r => <span title={PRESENCE_NOTE[r.presence] || ''}>{r.model}{r.presence !== 'both' ? ' *' : ''}</span> },
    ...(tokens ? [
      { key: 'theirs_tokens', label: 'Invoice tokens', align: 'right', sortable: true, render: r => fmtInt(r.theirs_tokens) },
      { key: 'ours_tokens', label: 'Recorded tokens', align: 'right', sortable: true, render: r => fmtInt(r.ours_tokens) },
      { key: 'diff_tokens', label: 'Difference', align: 'right', sortable: true, render: r => `${fmtDiff(r.diff_tokens)} (${fmtPct(r.pct_tokens)})` },
    ] : []),
    ...(cost ? [
      { key: 'theirs_cost_usd', label: 'Invoice cost', align: 'right', sortable: true, render: r => fmtUsd(r.theirs_cost_usd) },
      { key: 'ours_cost_usd', label: 'Recorded cost', align: 'right', sortable: true, render: r => fmtUsd(r.ours_cost_usd) },
      { key: 'diff_cost_usd', label: 'Cost difference', align: 'right', sortable: true, render: r => `${fmtUsd(r.diff_cost_usd)} (${fmtPct(r.pct_cost)})` },
    ] : []),
  ]
  const totals = report && report.totals
  const splitColumns = [
    { key: 'name', label: 'Workspace', sortable: true, render: r => <span className="text-gray-200">{r.name}</span> },
    { key: 'departmentText', label: 'Department', sortable: true, render: r => <RowChips scope={r.scope} dimension="department" /> },
    { key: 'requests', label: 'Requests', align: 'right', sortable: true, render: r => fmtInt(r.requests) },
    { key: 'tokens', label: 'Recorded tokens', align: 'right', sortable: true, render: r => fmtInt(r.tokens) },
    { key: 'cost_usd', label: 'Recorded cost', align: 'right', sortable: true, render: r => fmtUsd(r.cost_usd) },
  ]

  return (
    <AccountGate>
      <div className="space-y-4" data-testid="account-reconciliation">
        <PageHeader title="Reconciliation">
          <button type="button" className={BTN} onClick={reloadImports}>Refresh</button>
        </PageHeader>
        <p className="text-xs text-gray-400">
          Compare a provider usage export with what was recorded. Download the export from the provider yourself and choose it
          here: the file itself is not kept (only days, models, token counts and dollars). To have the figures pulled
          automatically instead, set up a usage pull under Integrations (&quot;Pull usage and billing&quot;); those comparisons are marked
          &quot;Pulled automatically&quot;.
          {schema && schema.thresholds ? ` A day and model is OK up to ${schema.thresholds.ok_pct}% difference, Review up to ${schema.thresholds.review_pct}%, Mismatch above that (instance settings).` : ''}
        </p>

        <div className="glass-card p-4 flex flex-wrap items-end gap-3" data-testid="reconcile-import-form">
          <label className="text-xs text-gray-300 flex flex-col gap-1" htmlFor="reconcile-provider">Provider
            <EnumSelect id="reconcile-provider" testid="reconcile-provider" value={provider} rows={rows} onChange={setProvider} />
          </label>
          <label className="text-xs text-gray-300 flex flex-col gap-1" htmlFor="reconcile-file">Export file (CSV or JSON)
            <input id="reconcile-file" data-testid="reconcile-file" type="file" accept=".csv,.json,text/csv,application/json"
              className="text-xs text-gray-200" onChange={e => setFile((e.target.files && e.target.files[0]) || null)} />
          </label>
          <button type="button" className={BTN} disabled={!provider || !file || busy || tooBig} onClick={upload} data-testid="reconcile-import">
            {busy ? 'Importing…' : 'Import and compare'}
          </button>
          {tooBig ? <span className="text-xs text-amber-300">That file is larger than {MAX_MB(schema.max_file_bytes)} MB.</span> : null}
        </div>
        {note ? <Alert tone={note.tone} testid="reconcile-note">{note.text}</Alert> : null}

        <DataTable rows={imports || []} rowKey="import_id" loading={loading} error={error} columns={importColumns} testid="reconcile-imports"
          defaultSort={{ key: 'imported_at', dir: 'desc' }} empty={{ title: 'No export imported yet', body: 'Choose a provider and a file above.' }} />

        {selected ? (
          <section className="space-y-3" data-testid="reconcile-report">
            {reportError ? <Alert tone="error">{String(reportError)}</Alert> : null}
            {reportLoading && !report ? <p className="text-xs text-gray-400">Comparing…</p> : null}
            {report ? <>
              <div className="flex items-center gap-3 flex-wrap">
                <h2 className="text-sm font-bold text-white">{report.import.file_name || report.import.import_id}</h2>
                <StatusBadge status={badgeOf(report.overall).status} label={badgeOf(report.overall).label} />
                <span className="text-xs text-gray-400" data-testid="reconcile-summary">{summaryLine(report)}</span>
              </div>
              {totals ? (
                <p className="text-xs text-gray-300 font-mono" data-testid="reconcile-totals">
                  {tokens ? `Tokens: invoice ${fmtInt(totals.theirs_tokens)}, recorded ${fmtInt(totals.ours_tokens)}, difference ${fmtDiff(totals.diff_tokens)} (${fmtPct(totals.pct_tokens)}). ` : ''}
                  {cost ? `Cost: invoice ${fmtUsd(totals.theirs_cost_usd)}, recorded ${fmtUsd(totals.ours_cost_usd)} (${fmtPct(totals.pct_cost)}).` : ''}
                </p>
              ) : null}
              {report.ignored_recorded_rows || report.other_provider_rows ? (
                <p className="cc-text-label text-gray-500">
                  Left out: {fmtInt(report.ignored_recorded_rows)} recorded rows outside the invoice period and {fmtInt(report.other_provider_rows)} of other providers' models.
                </p>
              ) : null}
              <section className="space-y-2" data-testid="reconcile-by-workspace" aria-busy={reportSettling}>
                <h3 className="text-sm font-bold text-gray-200">Recorded by workspace</h3>
                <p className="cc-text-label text-gray-500">
                  An invoice has no workspace, so the comparison above is always the whole organization. This is the recorded side of the
                  same period split by workspace and department (what each accounts for of the recorded total).
                </p>
                {split ? <>
                  <RowScopeFilters options={split.options} loading={reportLoading} filter={filter} onChange={setScope} dimensions={['workspace', 'department']} noun="recorded usage" />
                  {split.rollup && split.rollup.by_department.length ? (
                    <p className="text-xs text-gray-300 font-mono" data-testid="reconcile-by-department">
                      {split.rollup.by_department.map(d => `${d.name}: ${fmtUsd(d.sums.cost_usd)}`).join(' · ')}
                      {split.rollup.unassigned.rows ? ` · No department: ${fmtUsd(split.rollup.unassigned.sums.cost_usd)}` : ''}
                    </p>
                  ) : null}
                  <DataTable rows={split.rows.map(r => ({ ...r, departmentText: rowSortText(r.scope, 'department') }))} rowKey="workspace_id" columns={splitColumns}
                    testid="reconcile-workspaces" loading={reportSettling} defaultSort={{ key: 'cost_usd', dir: 'desc' }}
                    empty={filterActive(filter) ? { title: 'No recorded usage for this filter', body: 'Clear the workspace or department filter to see every workspace.' }
                      : { title: 'No recorded usage in this period', body: 'The proxy recorded no requests between the first and last day of the invoice.' }} />
                </> : <p className="text-xs text-gray-500" data-testid="reconcile-by-workspace-unavailable">The split by workspace is unavailable right now.</p>}
              </section>
              <label className="text-xs text-gray-300 inline-flex items-center gap-2">
                <input type="checkbox" checked={showAll} onChange={e => setShowAll(e.target.checked)} data-testid="reconcile-show-all" /> Show the rows that are OK too
              </label>
              <DataTable rows={visibleRows(report, showAll).map((r, i) => ({ ...r, id: `${r.day}|${r.model}|${i}` }))} rowKey="id" columns={reportColumns}
                testid="reconcile-rows"
                empty={{ title: 'Nothing to review', body: 'Every day and model is within the OK threshold.' }} />
              <p className="cc-text-label text-gray-500">
                * on one side only. Days are UTC on both sides. Differences have known causes that are not errors: cache pricing, batch
                discounts, a model billed by another account, and the price table being older than the invoice. See &quot;How we count&quot; in the docs.
              </p>
            </> : null}
          </section>
        ) : null}
      </div>
    </AccountGate>
  )
}
