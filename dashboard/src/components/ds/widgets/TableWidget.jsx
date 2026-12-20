import React from 'react'
import { Link } from 'react-router-dom'
import DataTable from '../DataTable'
import { formatValue, tableColumns, valueKind } from '../../../ds/widgets'
import { arr, childCounts, fmtCost, fmtDuration, fmtUsd, fmtWhen, num, runTabUrl, runTitle } from '../../../runsShared'
import { modelNames, modelsTitle } from '../../../ds/runSummary'

const DIM_LABEL = { workspace: 'Workspace', application: 'Application', agent: 'Agent', model: 'Model', client: 'Source', namespace: 'Namespace', day: 'Day', hour: 'Hour' }

/* The runs table (spec.source 'runs'): the same columns and formats as Classic's "Most expensive runs" table, over the run
   objects the server returns (run_id, started_at, client, models, duration_s, subagents, total_cost_usd, total_cache_misses ...). */
function runColumns() {
  return [
    { key: 'run', label: 'Run', render: (r) => <Link to={runTabUrl(r.run_id)} className="text-cyan-300 hover:underline">{runTitle(r)}</Link> },
    { key: 'started_at', label: 'Started', render: (r) => fmtWhen(r.started_at) },
    { key: 'client', label: 'Source', render: (r) => r.client || '—' },
    { key: 'models', label: 'Models', render: (r) => <span title={modelsTitle(r.total_models_used)}>{modelNames(r.total_models_used, r.model) || '—'}</span> },
    { key: 'duration_s', label: 'Duration', align: 'right', render: (r) => fmtDuration(r.duration_s) },
    { key: 'subagents', label: 'Subagents', align: 'right', render: (r) => <span title={childCounts(r)}>{num(r.subagents)} sub{num(r.side_calls) ? ` +${num(r.side_calls)} side` : ''}</span> },
    { key: 'total_cost_usd', label: 'Cost (lifetime)', align: 'right', render: (r) => <span title={`in window: ${fmtUsd(r.window_cost_usd)}`}>{fmtCost(r.total_cost_usd, r.total_cost_approximate)}</span> },
    { key: 'cache', label: 'Cache', align: 'right', render: (r) => <span className={num(r.total_cache_misses) ? 'text-amber-300' : ''}>{num(r.total_cache_misses)} misses</span> },
  ]
}

/* A table widget over the answer. Run table: the Classic columns. Metric table (dimension X): one row per `key` with the metric
   value formatted by its value kind (and a `series` column when the answer has one). A row with `to` links its first column.
   Props: spec, result ({rows, columns?, metric?}), schema. */
export default function TableWidget({ spec, result, schema }) {
  const rows = arr(result.rows)
  if (spec.source === 'runs') {
    return <DataTable columns={runColumns()} rows={rows.map((r) => ({ ...r, id: r.run_id }))} rowKey="id" pageSize={spec.limit || 10} testid={spec.testid ? `${spec.testid}-table` : undefined} />
  }
  const kind = (result.metric && result.metric.value_kind) || valueKind(spec, schema, rows[0])
  const hasSeries = rows.some((r) => r.series !== undefined && r.series !== null)
  const metricLabel = (result.metric && result.metric.label) || spec.title || spec.metric || 'Value'
  const cols = (spec.options && spec.options.columns) || result.columns
  if (Array.isArray(cols) && cols.length) {
    const norm = tableColumns(spec, result).map((c, i) => ({ key: c.key, label: c.label, sortable: true,
      render: (r) => (i === 0 && r.to ? <Link to={r.to} className="text-cyan-300 hover:underline">{String(r[c.key] ?? '')}</Link> : (r[c.key] === null || r[c.key] === undefined ? '' : String(r[c.key]))) }))
    return <DataTable columns={norm} rows={rows} rowKey={(r) => r.id ?? JSON.stringify(r)} pageSize={(spec.options && spec.options.limit) || 10} testid={spec.testid ? `${spec.testid}-table` : undefined} />
  }
  const columns = [
    { key: 'key', label: DIM_LABEL[spec.dimension] || 'Name', sortable: true, render: (r) => (r.to ? <Link to={r.to} className="text-cyan-300 hover:underline">{r.key || '—'}</Link> : (r.key || '—')) },
    ...(hasSeries ? [{ key: 'series', label: 'Series', sortable: true, render: (r) => r.series ?? '' }] : []),
    { key: 'value', label: metricLabel, sortable: true, align: 'right', render: (r) => formatValue(r.value, kind) },
  ]
  return <DataTable columns={columns} rows={rows.map((r, i) => ({ ...r, _k: `${r.key}|${r.series ?? ''}|${i}` }))} rowKey="_k" pageSize={10} testid={spec.testid ? `${spec.testid}-table` : undefined} />
}
