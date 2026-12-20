import { CATALOG_LABEL, CATALOG_LABEL_PLURAL } from '../../ds/terms'
import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { day } from '../workspace/panels'
import { ASSET_KIND_LABELS, explorerPath, kindLabel, pageTabs, resolveTab } from '../../ds/explorer'
import { accessRows } from '../../ds/toolAccess'
import { accountApi, catalogApi, r1Api, wsApi } from '../../workspaceApi'
import { useStore } from '../../store'
import RegisterAssetDialog from './RegisterAssetDialog'
import LevelHome from './LevelHome'
import { AccessChip, LabelChips, MirrorBadge, NotFound, Permissions, ReadOnlyChip, Status, Tiles, orNotFound, usd } from './common'
import Alert from '../../components/ds/Alert'

// The page of an organization, catalog or schema (slice 3 spec 6.2), from GET /api/catalog/nodes/{id}. The tabs come
// from the URL; a browse-only node shows its header and no tabs. Actions are shown to org admins only when the server
// answered can_manage (the server still decides each write).

const TAB_LABELS = { catalogs: CATALOG_LABEL_PLURAL, schemas: 'Schemas', assets: 'Assets', overview: 'Overview', permissions: 'Permissions' }
const TOOL_KINDS = new Set(['tool', 'mcp_server'])

function sumOver(ids, sums, key) {
  let n = 0
  let any = false
  for (const id of ids) {
    const s = sums && sums[id]
    if (s && typeof s[key] === 'number') { n += s[key]; any = true }
  }
  return any ? n : null
}

function privilegeText(n) {
  return n && n.privilege ? n.privilege : 'path only'
}

// Org page, `catalogs`: the catalogs of the tree with their totals over my readable schemas.
function CatalogsTab({ base, index, orgId, sums, bindingOf, inWorkspace }) {
  const navigate = useNavigate()
  const rows = (index.children.get(orgId) || []).map(id => index.byId.get(id)).filter(Boolean).map(c => {
    const schemas = index.children.get(c.id) || []
    return { ...c, schemas: schemas.length, assets: sumOver(schemas, sums, 'assets'), runs: sumOver(schemas, sums, 'runs'),
      month_usd: sumOver(schemas, sums, 'month_usd'), binding: bindingOf(c.id), my: privilegeText(c) }
  })
  const columns = [
    { key: 'name', label: CATALOG_LABEL, sortable: true, render: c => <Link className="text-cyan-300" to={explorerPath(base, c.id)}>{c.name}</Link> },
    { key: 'schemas', label: 'Schemas', sortable: true, align: 'right' },
    { key: 'assets', label: 'Assets', sortable: true, align: 'right', render: c => c.assets ?? '—' },
    { key: 'runs', label: 'Runs', sortable: true, align: 'right', render: c => c.runs ?? '—' },
    { key: 'month_usd', label: 'Spend this month', sortable: true, align: 'right', render: c => usd(c.month_usd) },
    ...(inWorkspace ? [{ key: 'binding', label: 'Binding', render: c => (c.binding === 'read_only' ? 'read only' : c.binding ? 'read/write' : '—') }] : []),
    { key: 'my', label: 'My access', sortable: true },
  ]
  return <DataTable testid="explorer-catalogs" rows={rows} columns={columns} onRowClick={c => navigate(explorerPath(base, c.id))}
    search={{ placeholder: 'Search catalogs…', fields: ['name'] }} defaultSort={{ key: 'name', dir: 'asc' }}
    empty={{ title: `No ${CATALOG_LABEL_PLURAL.toLowerCase()} to show`, body: inWorkspace ? 'No catalog is bound to this workspace yet.' : 'Nothing to browse yet.' }} />
}

// Catalog page, `schemas`.
function SchemasTab({ base, index, catalogId, sums }) {
  const navigate = useNavigate()
  const rows = (index.children.get(catalogId) || []).map(id => index.byId.get(id)).filter(Boolean).map(s => {
    const t = (sums && sums[s.id]) || {}
    return { ...s, assets: t.assets ?? null, runs: t.runs ?? null, month_usd: t.month_usd ?? null, my: privilegeText(s) }
  })
  return <DataTable testid="explorer-schemas" rows={rows} onRowClick={s => navigate(explorerPath(base, s.id))} columns={[
    { key: 'name', label: 'Schema', sortable: true, render: s => <Link className="text-cyan-300" to={explorerPath(base, s.id)}>{s.name}</Link> },
    { key: 'assets', label: 'Assets', sortable: true, align: 'right', render: s => s.assets ?? '—' },
    { key: 'runs', label: 'Runs', sortable: true, align: 'right', render: s => s.runs ?? '—' },
    { key: 'month_usd', label: 'Spend this month', sortable: true, align: 'right', render: s => usd(s.month_usd) },
    { key: 'my', label: 'My access', sortable: true }]}
    search={{ placeholder: 'Search schemas…', fields: ['name'] }} defaultSort={{ key: 'name', dir: 'asc' }}
    empty={{ title: 'No schemas in this catalog' }} />
}

// Schema page, `assets`; in a workspace a Tool access column for tool / mcp_server (slice 2's verdicts).
export function AssetsTab({ base, ws, assets, mirrors, empty }) {
  const navigate = useNavigate()
  const hasTools = ws && (assets || []).some(a => TOOL_KINDS.has(a.kind))
  const [{ data: tools, loading: toolsLoading }] = useLoad(() => (hasTools ? wsApi.tools(ws).catch(() => null) : null), [ws, hasTools])
  const verdicts = useMemo(() => new Map(accessRows(tools).map(r => [r.asset_id, r])), [tools])
  const rows = (assets || []).map(a => ({ ...a, kind_label: kindLabel(a.kind) }))
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: a => <Link className="text-cyan-300 font-mono" to={explorerPath(base, a.id)}>{a.name}</Link> },
    { key: 'kind_label', label: 'Kind', sortable: true },
    { key: 'description', label: 'Description', render: a => <span className="text-gray-400">{a.description || '—'}</span> },
    { key: 'created_at', label: 'Created', sortable: true, render: a => day(a.created_at) },
    ...(mirrors && Object.keys(mirrors).length ? [{ key: '_mirror', label: 'Databricks', render: a => {
      const m = mirrors[a.id]
      if (!m) return '—'
      return <span className="inline-flex flex-wrap items-center gap-1"><span className="text-gray-400 font-mono text-[11px]">{m.source_type}</span><LabelChips labels={m.labels} /></span>
    } }] : []),
    ...(ws ? [{ key: '_tool', label: 'Tool access', render: a => {
      if (!TOOL_KINDS.has(a.kind)) return '—'
      const v = verdicts.get(a.id)
      if (!v) return <span className="text-gray-600">{tools ? 'not listed' : toolsLoading ? '…' : 'unavailable'}</span>
      return <StatusBadge status={v.status} label={v.status === 'allowed' ? 'allowed' : `withheld — ${v.reason_text}`} />
    } }] : []),
  ]
  const kinds = [...new Set((assets || []).map(a => a.kind))]
  return <DataTable testid="explorer-assets" rows={rows} columns={columns} onRowClick={a => navigate(explorerPath(base, a.id))}
    search={{ placeholder: 'Search assets…', fields: ['name', 'description'] }}
    filters={[{ key: 'kind', label: 'Kind', options: kinds.map(k => ({ value: k, label: ASSET_KIND_LABELS[k] || k })) }]}
    defaultSort={{ key: 'name', dir: 'asc' }}
    empty={empty ? { title: empty } : { title: 'No assets registered', body: 'An org admin registers agents, tools, prompts and more in a schema.' }} />
}

function OverviewTab({ detail }) {
  const s = detail.summary
  const byKind = s && s.assets && typeof s.assets === 'object' ? Object.entries(s.assets) : []
  return (
    <div className="space-y-4" data-testid="explorer-overview">
      <Tiles summary={s} testidPrefix="overview" />
      {detail.node.kind === 'namespace' && (
        <div>
          <h3 className="text-xs font-semibold text-gray-400 mb-1">Assets by kind</h3>
          {byKind.length === 0 ? <p className="text-xs text-gray-600">No assets registered.</p> : (
            <dl className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
              {byKind.map(([k, n]) => <div key={k}><dt className="text-gray-500">{kindLabel(k)}</dt><dd className="text-gray-200">{n}</dd></div>)}
            </dl>
          )}
        </div>
      )}
    </div>
  )
}

export default function NodePage({ id, tab, base, ws, isAdmin, index, bindings, onSchemaAssets, onTreeChanged }) {
  const [{ data, loading, error }, reload] = useLoad(() => orNotFound(catalogApi.node(id)), [id])
  const setSummary = useStore(s => s.setWorkspaceSummary)
  const [dialog, setDialog] = useState(null)
  const [msg, setMsg] = useState('')
  const inWorkspace = !!ws
  useEffect(() => { setMsg('') }, [id])

  // A schema's answer seeds the tree's asset rows under it.
  const detail = data && !data.notFound && data.node ? data : null
  useEffect(() => {
    if (detail && detail.node.kind === 'namespace' && onSchemaAssets) onSchemaAssets(detail.node.id, detail.assets || [])
  }, [detail]) // eslint-disable-line react-hooks/exhaustive-deps

  if (error) return <Alert>{error}</Alert>
  if (data && data.notFound) return <NotFound />
  if (!detail) return loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div> : null

  const node = detail.node
  const kind = node.kind
  const bindingOf = cid => {
    const b = (bindings || []).find(x => x && x.catalog === cid)
    return b ? b.access : null
  }
  const readOnly = inWorkspace && kind === 'catalog' && bindingOf(node.id) === 'read_only'
  const canManage = detail.can_manage === true
  const path = Array.isArray(detail.path) ? detail.path : []
  const catalogName = (path.find(p => p.kind === 'catalog') || {}).name
  const title = kind === 'org' ? (inWorkspace ? 'Workspace catalogs' : CATALOG_LABEL_PLURAL) : node.name
  const catalogCount = kind === 'org' ? (index.children.get(node.id) || []).length : 0
  const subtitle = kind === 'org' ? `${catalogCount} ${catalogCount === 1 ? 'catalog' : 'catalogs'}`
    : kind === 'namespace' ? `${catalogName ? `${catalogName} › ` : ''}${node.name} · ${node.id}` : `${kindLabel(kind)} · ${node.id}`

  // The org page always lists the catalogs of the tree (what I may browse); other nodes need read for their contents.
  const browseOnly = kind !== 'org' && !detail.readable
  // A schema that is not readable still lists the assets the principal's own asset grants open (contract 5).
  const tabIds = pageTabs(kind, detail.readable, detail.assets, { canManage, mode: inWorkspace ? 'shared' : 'local' })
  const grantedOnly = browseOnly && tabIds.length > 0
  const active = resolveTab(tabIds, tab)
  // The level home (figures, Needs attention, comparison, Data handled) sits above the page's first tab.
  const showHome = (kind === 'org' || kind === 'catalog' || kind === 'namespace') && (kind === 'org' || detail.readable === true) && tabIds.length > 0 && tabIds[0] !== 'permissions'
  const body = t => {
    if (t === 'catalogs') return <CatalogsTab base={base} index={index} orgId={node.id} sums={detail.child_summaries} bindingOf={bindingOf} inWorkspace={inWorkspace} />
    if (t === 'schemas') return <SchemasTab base={base} index={index} catalogId={node.id} sums={detail.child_summaries} />
    if (t === 'assets') return <AssetsTab base={base} ws={ws} assets={detail.assets} mirrors={detail.asset_mirrors} />
    if (t === 'overview') return <OverviewTab detail={detail} />
    if (t === 'permissions') return <Permissions nodeId={node.id} ws={ws} isAdmin={isAdmin} />
    return null
  }
  const tabs = tabIds.map(t => ({ id: t, label: TAB_LABELS[t] || t, render: () => (
    showHome && t === tabIds[0]
      ? <div className="space-y-4"><LevelHome detail={detail} index={index} base={base} isAdmin={isAdmin} />{body(t)}</div>
      : body(t)) }))

  const actions = []
  if (isAdmin && kind === 'org') actions.push({ label: 'Create catalog', onClick: () => setDialog('catalog') })
  if (isAdmin && canManage && kind === 'catalog' && !browseOnly) actions.push({ label: 'Create schema', onClick: () => setDialog('schema') })
  if (isAdmin && canManage && kind === 'namespace' && !browseOnly) actions.push({ label: 'Register asset', onClick: () => setDialog('asset') })

  const badges = kind === 'org' ? [] : [<AccessChip key="a" effective={detail.effective} access={detail.access} />,
    readOnly ? <ReadOnlyChip key="ro" /> : null,
    detail.mirror ? <MirrorBadge key="m" mirror={detail.mirror} /> : null,
    detail.mirror ? <LabelChips key="l" labels={detail.mirror.labels} /> : null].filter(Boolean)

  const afterTree = () => { if (onTreeChanged) onTreeChanged() }
  const refreshSummary = () => wsApi.summary(ws).then(d => setSummary({ ...d, id: d.id || ws }), () => {})

  return (
    <div data-testid="catalog-detail" data-kind={kind} className="space-y-4">
      <DetailPage testid={`explorer-${kind}`} title={title} subtitle={subtitle} badges={badges} actions={actions}
        tabs={tabs} tab={active} tabTo={t => explorerPath(base, node.id, t)}>
        {browseOnly && !grantedOnly && <p className="text-gray-500 text-xs" data-testid="browse-only">You can see this exists; its contents need read access.</p>}
        {grantedOnly && <p className="text-gray-500 text-xs" data-testid="granted-only">Only the assets you were granted are listed; the rest of this schema needs read access.</p>}
      </DetailPage>
      {/* The totals stay in view under the other tabs (the Overview tab shows them itself). */}
      {!browseOnly && kind !== 'org' && detail.summary && active !== 'overview' && !(showHome && active === tabIds[0]) && (
        <div className="border-t border-white/5 pt-3"><Tiles summary={detail.summary} /></div>
      )}
      <Status text={msg} />
      {dialog === 'catalog' && (
        <CreateDialog title="Create catalog" fields={[
          { name: 'name', label: 'Name', type: 'text', required: true },
          ...(inWorkspace ? [{ name: 'bind', label: 'Bind', type: 'checkbox', default: true, checkboxLabel: 'Bind to this workspace (read/write)' }] : [])]}
          onSubmit={async v => {
            const out = await r1Api.createCatalog(v.name.trim())
            if (inWorkspace && v.bind && out && out.id) {
              // The catalog exists now: a failed bind is reported, not thrown (a retry would create a second one).
              try {
                await accountApi.bind(ws, out.id, 'read_write')
              } catch (e) {
                return { ...out, message: `Catalog created; binding it to this workspace failed: ${e.message || 'unavailable'}` }
              }
              await refreshSummary()
            }
            return out || { ok: true }
          }}
          onClose={out => { setDialog(null); if (out) { setMsg(out.message || 'Catalog created'); afterTree(); reload() } }} />
      )}
      {dialog === 'schema' && (
        <CreateDialog title="Create schema" fields={[{ name: 'name', label: 'Name', type: 'text', required: true }]}
          onSubmit={v => r1Api.createNamespace(node.id, v.name.trim())}
          onClose={out => { setDialog(null); if (out) { setMsg('Schema created'); afterTree(); reload() } }} />
      )}
      {dialog === 'asset' && (
        <RegisterAssetDialog schemaId={node.id} schemaLabel={`${catalogName ? `${catalogName} › ` : ''}${node.name}`} shared={inWorkspace}
          onClose={out => { setDialog(null); if (out) { setMsg(out.message || 'Registered'); reload() } }} />
      )}
    </div>
  )
}

export { AssetsTab as ExplorerAssets }
