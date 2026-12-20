import { useEffect, useMemo } from 'react'
import { Link } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { day } from '../workspace/panels'
import { explorerPath, kindLabel, resolveTab, tabsFor, whereRows } from '../../ds/explorer'
import { accessRows, countOutcome, reasonText } from '../../ds/toolAccess'
import { catalogApi, wsApi } from '../../workspaceApi'
import { useStore } from '../../store'
import ProvenanceSection from '../../components/ds/ProvenanceSection'
import EffectivePolicy from '../../components/ds/EffectivePolicy'
import { AccessChip, LabelChips, MirrorBadge, NotFound, Permissions, orNotFound } from './common'
import Alert from '../../components/ds/Alert'

// An asset's page (slice 3 spec 6.2), from GET /api/catalog/assets/{id} (a 404 for anything I may not read). Tabs:
// overview; usage (a tool or MCP server, in a workspace: slice 2's 7-day counts for its tool key); permissions (when
// the server answered can_manage on its schema: the schema's grants). The tool verdict is slice 2's answer
// (GET /api/w/{ws}/tools), matched by asset id.

const TAB_LABELS = { overview: 'Overview', usage: 'Usage', policy: 'Effective policy', permissions: 'Permissions', versions: 'Versions', provenance: 'Provenance' }
const TOOL_KINDS = new Set(['tool', 'mcp_server'])

function when(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

// Does a counted tool key belong to this registration? A tool: its name; an MCP server: mcp__<name>__<tool>.
function keyOf(asset) {
  if (asset.kind === 'mcp_server') return k => typeof k === 'string' && k.startsWith(`mcp__${asset.name}__`)
  return k => k === asset.name
}

function ToolVerdict({ ws, asset, fallback }) {
  const [{ data, loading }] = useLoad(() => wsApi.tools(ws).catch(() => null), [ws, asset.id])
  const row = useMemo(() => accessRows(data).find(r => r.asset_id === asset.id), [data, asset.id])
  if (loading && !data) return <span className="text-gray-600">…</span>
  if (row) return <span data-testid="tool-verdict"><StatusBadge status={row.status} label={row.status === 'allowed' ? 'allowed' : `withheld — ${row.reason_text}`} /></span>
  if (fallback && fallback.verdict) {
    const ok = fallback.verdict === 'allowed'
    return <span data-testid="tool-verdict"><StatusBadge status={ok ? 'allowed' : 'withheld'} label={ok ? 'allowed' : `withheld — ${reasonText(fallback.verdict)}`} /></span>
  }
  return <span className="text-gray-500" data-testid="tool-verdict">not listed (this registration governs nothing here)</span>
}

function BoundTo({ rows }) {
  if (!rows.length) return <span className="text-gray-500" data-testid="asset-where">no workspace you can see</span>
  return (
    <span className="inline-flex flex-wrap gap-x-3 gap-y-1" data-testid="asset-where">
      {rows.map(r => (
        <span key={r.id} title={`bound by ${r.by}${r.at ? ` · ${when(r.at)}` : ''}`}>
          <Link className="text-cyan-300" to={r.href}>{r.name}</Link>
          <span className="text-gray-500"> ({r.access_label}{r.archived ? ', archived' : ''})</span>
        </span>
      ))}
    </span>
  )
}

function Overview({ base, ws, data }) {
  const a = data.asset
  const path = data.path || []
  const schema = path[path.length - 1]
  const rows = [
    ['Kind', kindLabel(a.kind)],
    ['Description', a.description || '—'],
    ['Schema', schema ? <Link className="text-cyan-300" to={explorerPath(base, schema.id)}>{path.filter(p => p.kind !== 'org').map(p => p.name).join(' › ')}</Link> : '—'],
    ['Registered', `${a.created_by || '—'} · ${day(a.created_at)}`],
    ...(Array.isArray(data.where) ? [['Bound to', <BoundTo rows={whereRows(data)} />]] : []),
    ...(data.mirror ? [['Source', <span className="font-mono" data-testid="asset-source">{data.mirror.source_full_name || '—'}</span>],
      ['Mirror', <span className="inline-flex flex-wrap items-center gap-2"><MirrorBadge mirror={data.mirror} /><LabelChips labels={data.mirror.labels} /></span>]] : []),
    ...(data.governs ? [['Governs', <span className="font-mono">{data.governs}</span>]] : []),
    ...(ws && TOOL_KINDS.has(a.kind) ? [['Tool access', <ToolVerdict ws={ws} asset={a} fallback={data.tool_access} />]] : []),
  ]
  return (
    <dl className="grid grid-cols-[9rem_1fr] gap-x-4 gap-y-2 text-xs" data-testid="asset-overview">
      {rows.map(([k, v]) => [
        <dt key={`${k}-t`} className="text-gray-500">{k}</dt>,
        <dd key={`${k}-d`} className="text-gray-200">{v}</dd>,
      ])}
    </dl>
  )
}

function Usage({ ws, asset }) {
  const [{ data, loading, error }] = useLoad(() => wsApi.toolAccess(ws, 7), [ws, asset.id])
  const mine = keyOf(asset)
  const rows = ((data && data.counts) || []).filter(c => c && mine(c.tool)).map(c => ({ ...c, key: `${c.tool}:${c.outcome}` }))
  return (
    <div className="space-y-2" data-testid="asset-usage">
      <p className="text-[11px] text-gray-500">Tool decisions in this workspace over the last 7 days for {asset.kind === 'mcp_server' ? <span className="font-mono">mcp__{asset.name}__*</span> : <span className="font-mono">{asset.name}</span>}.</p>
      <DataTable rows={rows} rowKey="key" loading={loading} error={error} columns={[
        { key: 'tool', label: 'Tool', sortable: true, render: c => <span className="font-mono text-gray-200">{c.tool}</span> },
        { key: 'outcome', label: 'Outcome', sortable: true, render: c => countOutcome(c) },
        { key: 'count', label: 'Count', sortable: true, align: 'right' },
        { key: 'last_seen', label: 'Last seen', sortable: true, render: c => when(c.last_seen) }]}
        defaultSort={{ key: 'count', dir: 'desc' }} empty={{ title: 'No decisions in the last 7 days' }} />
    </div>
  )
}

export default function AssetPage({ id, tab, base, ws, isAdmin, onResolved }) {
  const [{ data, loading, error }] = useLoad(() => orNotFound(catalogApi.asset(id)), [id])
  const setTrail = useStore(s => s.setExplorerTrail)
  const role = useStore(s => (s.user ? s.user.role : ''))
  const ok = data && !data.notFound && data.asset ? data : null
  const path = ok && Array.isArray(ok.path) ? ok.path : []
  const schema = path[path.length - 1]

  useEffect(() => {
    if (!ok) return undefined
    setTrail({ id, path: [...path, { id, name: ok.asset.name, kind: 'asset' }] })
    if (onResolved && schema) onResolved({ id, schema: schema.id })
    return () => setTrail(null)
  }, [ok]) // eslint-disable-line react-hooks/exhaustive-deps

  if (error) return <Alert>{error}</Alert>
  if (data && data.notFound) return <NotFound />
  if (!ok) return loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div> : null

  const a = ok.asset
  const tabIds = [...tabsFor('asset', { canManage: ok.can_manage === true, mode: ws ? 'shared' : 'local', assetKind: a.kind }), 'provenance']
  const active = resolveTab(tabIds, tab)
  const tabs = tabIds.map(t => ({ id: t, label: TAB_LABELS[t] || t, render: () => {
    if (t === 'usage') return <Usage ws={ws} asset={a} />
    if (t === 'policy') return <EffectivePolicy assetId={a.id} />
    if (t === 'provenance') return <ProvenanceSection data={ok} role={role} />
    if (t === 'permissions') return schema ? <Permissions nodeId={schema.id} ws={ws} isAdmin={isAdmin} note="Access to an asset comes from its schema." /> : null
    return <Overview base={base} ws={ws} data={ok} />
  } }))
  const where = path.filter(p => p.kind !== 'org').map(p => p.name).join(' › ')
  return (
    <div data-testid="catalog-detail" data-kind="asset">
      <DetailPage testid="explorer-asset" title={a.name} subtitle={`${where ? `${where} · ` : ''}${a.id}`}
        badges={[<span key="k" className="badge badge-neutral text-[10px]" data-testid="asset-kind">{kindLabel(a.kind)}</span>,
          <AccessChip key="a" effective={ok.effective} access={ok.access} />,
          ok.mirror ? <MirrorBadge key="m" mirror={ok.mirror} /> : null]}
        tabs={tabs} tab={active} tabTo={t => explorerPath(base, a.id, t)} />
    </div>
  )
}
