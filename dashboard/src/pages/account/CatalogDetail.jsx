import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { BTN } from '../workspace/panels'
import { accountApi, r1Api } from '../../workspaceApi'
import { useStore } from '../../store'
import { AccountGate, principalOptions } from './common'
import Alert from '../../components/ds/Alert'

const TABS = [['schemas', 'Schemas'], ['workspaces', 'Workspaces'], ['permissions', 'Permissions']]

function Schemas({ catalog, nodes, onChanged }) {
  const [creating, setCreating] = useState(false)
  const rows = nodes.filter(n => n.parent === catalog.id)
  return (
    <div className="space-y-3">
      <DataTable rows={rows} columns={[
        { key: 'name', label: 'Schema', sortable: true, render: n => <Link to={`/account/catalogs/${catalog.id}/schemas/${n.id}`} className="text-cyan-300 hover:underline">{n.name}</Link> },
        { key: 'id', label: 'Id', render: n => <span className="font-mono text-gray-400">{n.id}</span> }]}
        defaultSort={{ key: 'name', dir: 'asc' }} empty={{ title: 'No schemas yet' }}
        actions={<button type="button" className={BTN} onClick={() => setCreating(true)}>+ Create schema</button>} />
      {creating && (
        <CreateDialog title="Create schema" fields={[{ name: 'name', label: 'Name', type: 'text', required: true }]}
          onSubmit={v => r1Api.createNamespace(catalog.id, v.name.trim())}
          onClose={out => { setCreating(false); if (out) onChanged() }} />
      )}
    </div>
  )
}

// The workspaces that bind this catalog: the list answer's bindings when it carries them, else each workspace's detail.
function Workspaces({ catalog }) {
  const [{ data, loading, error }] = useLoad(async () => {
    const wss = await accountApi.workspaces()
    const full = await Promise.all(wss.slice(0, 100).map(w => (Array.isArray(w.bindings) ? w : accountApi.workspace(w.id).catch(() => w))))
    return full.flatMap(w => (w.bindings || []).filter(b => b.catalog === catalog.id).map(b => ({ ...w, access: b.access })))
  }, [catalog.id])
  return (
    <DataTable rows={data} loading={loading} error={error} columns={[
      { key: 'name', label: 'Workspace', sortable: true, render: w => <Link className="text-cyan-300" to={`/account/workspaces/${w.id}`}>{w.name}</Link> },
      { key: 'access', label: 'Access', render: w => (w.access === 'read_only' ? 'read only' : 'read/write') },
      { key: 'status', label: 'Status', render: w => <StatusBadge status={w.status || 'active'} /> }]}
      defaultSort={{ key: 'name', dir: 'asc' }} empty={{ title: 'Not bound to any workspace' }} />
  )
}

function Permissions({ catalog, nodes }) {
  const scopes = new Map([[catalog.id, catalog.name], ...nodes.filter(n => n.parent === catalog.id).map(n => [n.id, `${catalog.name} › ${n.name}`])])
  const [{ data, loading, error }, reload] = useLoad(() => r1Api.grants().then(gs => gs.filter(g => scopes.has(g.scope))), [catalog.id, nodes.length])
  const [{ data: principals }] = useLoad(() => accountApi.principals(), [])
  const [granting, setGranting] = useState(false)
  const [revoking, setRevoking] = useState(null)
  return (
    <div className="space-y-3">
      <DataTable rows={data} loading={loading} error={error} rowKey={g => `${g.principal}-${g.scope}`} columns={[
        { key: 'principal', label: 'Principal', sortable: true },
        { key: 'scope', label: 'On', sortable: true, render: g => scopes.get(g.scope) || g.scope },
        { key: 'privilege', label: 'Privilege', sortable: true },
        { key: 'granted_by', label: 'By' },
        { key: '_a', label: '', align: 'right', render: g => <button type="button" className="text-[11px] font-mono text-red-300" onClick={() => setRevoking(g)}>Revoke</button> }]}
        search={{ placeholder: 'Search grants…', fields: ['principal', 'scope'] }}
        defaultSort={{ key: 'principal', dir: 'asc' }} empty={{ title: 'No grants on this catalog' }}
        actions={<button type="button" className={BTN} onClick={() => setGranting(true)}>+ Grant</button>} />
      {granting && (
        <CreateDialog title="Grant" submitLabel="Grant" fields={[
          { name: 'principal', label: 'User or group', type: 'select', required: true, options: principalOptions(principals) },
          { name: 'scope', label: 'On', type: 'select', required: true, default: catalog.id, options: [...scopes].map(([value, label]) => ({ value, label })) },
          { name: 'privilege', label: 'Privilege', type: 'select', required: true, default: 'read',
            options: ['browse', 'read', 'content', 'manage'].map(p => ({ value: p, label: p })) }]}
          onSubmit={v => r1Api.setGrant(v.principal, v.scope, v.privilege)}
          onClose={out => { setGranting(false); if (out) reload() }} />
      )}
      {revoking && (
        <ConfirmDialog title="Revoke grant" danger confirmLabel="Revoke"
          body={<>Revoke <b>{revoking.privilege}</b> on <b>{scopes.get(revoking.scope)}</b> from <b>{revoking.principal}</b>?</>}
          onConfirm={() => r1Api.revokeGrant(revoking.principal, revoking.scope)}
          onClose={out => { setRevoking(null); if (out) reload() }} />
      )}
    </div>
  )
}

// One namespace (schema) of the catalog: the data tree's level below the catalog (Organization > Catalog > Namespace),
// built only from the tree answer; what sits below it is listed when the tree carries it.
function NamespacePanel({ catalog, namespace, nodes }) {
  const below = nodes.filter(n => n.parent === namespace.id)
  return (
    <div className="space-y-3" data-testid="account-namespace">
      <div className="text-xs font-mono text-gray-400">Schema <b className="text-white">{namespace.name}</b> <span className="text-gray-500">({namespace.id})</span> in catalog <Link to={`/account/catalogs/${catalog.id}`} className="text-cyan-300 hover:underline">{catalog.name}</Link>. Workspaces reach it through grants on the catalog or this schema (see the catalog's Workspaces and Permissions tabs).</div>
      <DataTable rows={below} columns={[
        { key: 'name', label: 'Name', sortable: true },
        { key: 'kind', label: 'Kind' },
        { key: 'id', label: 'Id', render: n => <span className="font-mono text-gray-400">{n.id}</span> }]}
        defaultSort={{ key: 'name', dir: 'asc' }} empty={{ title: 'Nothing listed below this schema' }} />
    </div>
  )
}

function Detail() {
  const { catalogId, tab, namespaceId } = useParams()
  const setCrumbName = useStore(s => s.setCrumbName)
  const setCrumbChild = useStore(s => s.setCrumbChild)
  const [{ data, loading, error }, reload] = useLoad(() => r1Api.tree(), [])
  const nodes = data || []
  const catalog = nodes.find(n => n.id === catalogId && n.kind === 'catalog')
  useEffect(() => { setCrumbName(catalog && catalog.name); return () => setCrumbName(null) }, [catalog && catalog.name])
  const namespace = namespaceId ? nodes.find(n => n.id === namespaceId && n.parent === catalogId) : null
  useEffect(() => { setCrumbChild(namespace && namespace.name); return () => setCrumbChild(null) }, [namespace && namespace.name])
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!catalog) return <p className="text-gray-500 text-sm">Catalog not found.</p>
  if (namespaceId) {
    if (!namespace) return <p className="text-gray-500 text-sm">Schema not found in this catalog.</p>
    return <DetailPage testid="account-catalog" title={namespace.name} subtitle={`${catalog.name} / ${namespace.id}`}
      tabs={[{ id: 'schemas', label: 'Schema', render: () => <NamespacePanel catalog={catalog} namespace={namespace} nodes={nodes} /> }]}
      tab="schemas" tabTo={() => `/account/catalogs/${catalogId}/schemas/${namespaceId}`} />
  }
  const tabs = TABS.map(([id, label]) => ({ id, label, render: () => {
    if (id === 'workspaces') return <Workspaces catalog={catalog} />
    if (id === 'permissions') return <Permissions catalog={catalog} nodes={nodes} />
    return <Schemas catalog={catalog} nodes={nodes} onChanged={reload} />
  } }))
  return <DetailPage testid="account-catalog" title={catalog.name} subtitle={catalog.id} tabs={tabs} tab={tab || 'schemas'}
    tabTo={id => `/account/catalogs/${catalogId}/${id}`} />
}

export default function CatalogDetail() {
  return <AccountGate><Detail /></AccountGate>
}
