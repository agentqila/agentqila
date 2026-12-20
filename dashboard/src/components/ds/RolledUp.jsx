import { useMemo } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import DataTable from './DataTable'
import InfoTip from './InfoTip'
import Alert from './Alert'
import useLoad from './useLoad'
import { catalogApi } from '../../workspaceApi'
import { nodeFromSearch, rollupView, withNode } from '../../ds/registryView'
import { explorerPath } from '../../ds/explorer'

/* "Rolled up from below": one row per child of the chosen level (catalogs under the organization, namespaces under a catalog, assets
   under a namespace), with the four health measures, a severity and the impact of what fails. Every figure is Rust's
   (GET /api/catalog/rollup); this table words them and links a row to its own level. */
const TONE = { ok: 'text-emerald-300 border-emerald-400/40', warn: 'text-amber-300 border-amber-400/40', muted: 'text-gray-300 border-white/20', bad: 'text-red-300 border-red-400/40' }

export default function RolledUp({ base = '/context-catalog' }) {
  const [params] = useSearchParams()
  const node = nodeFromSearch(`?${params.toString()}`)
  const [{ data, loading, error }] = useLoad(() => catalogApi.rollup(node), [node])
  const view = useMemo(() => rollupView(data), [data])
  const search = `?${params.toString()}`
  const columns = [
    { key: 'name', label: view ? view.childLabel : 'Item', render: (r) => (r.level === 'asset'
      ? <Link className="font-mono text-cyan-300 hover:underline break-all" to={explorerPath(base, r.id)}>{r.name}</Link>
      : <Link className="font-mono text-cyan-300 hover:underline break-all" to={`${base}${withNode(search, r.id)}`}>{r.name}</Link>) },
    { key: 'subtitle', label: 'Size', render: (r) => <span className="text-gray-300">{r.subtitle}</span> },
    ...['owned', 'classified', 'under_policy', 'used_30d'].map((k, i) => ({ key: k, label: ['Owned', 'Classified', 'Under a policy', 'Used 30d'][i], align: 'right',
      render: (r) => (r.tiles.find((t) => t.key === k) || { text: '—' }).text })),
    { key: 'severity', label: 'Severity', render: (r) => <span data-testid={`rollup-severity-${r.id}`} className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 cc-text-meta ${TONE[r.severity.tone] || TONE.muted}`}>
      <span aria-hidden="true">{r.severity.icon}</span>{r.severity.text}</span> },
    { key: 'impact', label: 'Impact', render: (r) => <span className="text-gray-200">{r.impact}</span> },
  ]
  const rows = view ? view.rows.map((r) => ({ ...r, key: r.id })) : []
  return <section className="space-y-2" data-testid="rolled-up" aria-label="Rolled up from below">
    <div className="flex items-center gap-2"><h2 className="cc-text-label uppercase tracking-wider text-gray-400 font-mono">Rolled up from below</h2>
      <InfoTip label="About the roll-up">Each row is one level below the one you picked. Severity comes from its lowest health measure; impact counts the assets that fail a measure and the calls they carry in the last 30 days.</InfoTip></div>
    {error ? <Alert>{error}</Alert> : null}
    {view && view.note ? <p className="cc-text-label text-gray-400" data-testid="rollup-note">{view.note}</p> : null}
    <DataTable testid="rollup" rows={rows} rowKey="key" loading={loading && !data} columns={columns}
      empty={{ title: 'Nothing below this level', body: 'Pick a higher level, or register what your agents use.' }} />
  </section>
}
