import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import useLoad from '../../components/ds/useLoad'
import { BTN } from '../workspace/panels'
import { r1Api } from '../../workspaceApi'
import { AccountGate, PageHeader } from './common'
import { ADMIN_PAGES } from '../../ds/adminLayout'

function CatalogsTable() {
  const navigate = useNavigate()
  const [{ data, loading, error }, reload] = useLoad(() => r1Api.tree(), [])
  const [creating, setCreating] = useState(false)
  const nodes = data || []
  const rows = nodes.filter(n => n.kind === 'catalog')
    .map(c => ({ ...c, schemas: nodes.filter(n => n.parent === c.id).length }))
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: c => <span className="text-gray-200">{c.name}</span> },
    { key: 'id', label: 'Id', render: c => <span className="font-mono text-gray-400">{c.id}</span> },
    { key: 'schemas', label: 'Schemas', sortable: true, align: 'right' },
  ]
  return (
    <div className="space-y-4" data-testid="account-catalogs">
      <PageHeader title={ADMIN_PAGES.collections.label} about={ADMIN_PAGES.collections.about}>
        <Link to={ADMIN_PAGES.collections.aboutLink.to} className="text-sm text-cyan-300 hover:underline" data-testid="open-context-catalog">{ADMIN_PAGES.collections.aboutLink.label}</Link>
        <Link to="/account/organization" className="text-sm text-cyan-300 hover:underline" data-testid="open-in-tree">Open in tree (a workspace's Data group)</Link>
        <button type="button" className={BTN} onClick={() => setCreating(true)}>+ Create catalog</button>
      </PageHeader>
      <DataTable columns={columns} rows={rows} loading={loading} error={error}
        search={{ placeholder: 'Search catalogs…', fields: ['name', 'id'] }} defaultSort={{ key: 'name', dir: 'asc' }}
        onRowClick={c => navigate(`/account/catalogs/${c.id}`)} empty={{ title: 'No catalogs' }} />
      {creating && (
        <CreateDialog title="Create catalog" fields={[{ name: 'name', label: 'Name', type: 'text', required: true }]}
          onSubmit={v => r1Api.createCatalog(v.name.trim())}
          onClose={out => { setCreating(false); if (out) reload() }} />
      )}
    </div>
  )
}

export default function Catalogs() {
  return <AccountGate><CatalogsTable /></AccountGate>
}
