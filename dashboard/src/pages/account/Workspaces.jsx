import { useEffect, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { BTN, day } from '../workspace/panels'
import { accountApi, r1Api } from '../../workspaceApi'
import { useStore } from '../../store'
import { AccountGate, LocalInstallBanner, PageHeader, principalOptions } from './common'
import { ViewAsButton } from '../../components/ds/ViewAs'
import LevelChip from '../../components/ds/LevelChip'
import Alert from '../../components/ds/Alert'
import SampleOrgCard, { SampleBadge } from '../../components/ds/SampleOrg'
import { SplitByClientCard, ClientRouting } from '../../components/ds/SplitByClient'
import { departmentOptionsFor, defaultDepartmentId } from '../../ds/workspaceDepartment'

// The create-workspace form (spec 7.7): name, description, bound catalogs (read/write or read only), the schema runs
// land in (a schema of a read/write catalog), members and admins, and the runs-schema read grant.
export function workspaceFields(nodes, principals, existing, departments) {
  const catalogs = (nodes || []).filter(n => n.kind === 'catalog').map(n => ({ value: n.id, label: n.name }))
  const taken = new Set((existing || []).map(w => String(w.name).trim().toLowerCase()))
  const who = principalOptions(principals)
  return [
    { name: 'name', label: 'Name', type: 'text', required: true, placeholder: 'Finance',
      validate: v => (taken.has(v.trim().toLowerCase()) ? 'A name must be unique in the organization.' : null) },
    { name: 'description', label: 'Description', type: 'textarea' },
    { name: 'department_id', label: 'Department', type: 'select', required: true, default: defaultDepartmentId(departments), options: departmentOptionsFor(departments),
      help: 'Every workspace belongs to one department. It defaults to the default department of the organization and can be changed later.' },
    { name: 'rw', label: 'Bind read/write', type: 'multiselect', options: catalogs },
    { name: 'ro', label: 'Bind read only', type: 'multiselect', options: catalogs,
      validate: (v, all) => (v.some(c => (all.rw || []).includes(c)) ? 'A catalog is bound once: read/write or read only' : null) },
    { name: 'runs_schema_id', label: 'Runs land in', type: 'select', required: true,
      help: 'A schema of a catalog bound read/write.',
      options: values => (nodes || []).filter(n => n.kind === 'namespace' && (values.rw || []).includes(n.parent))
        .map(n => ({ value: n.id, label: `${(nodes.find(c => c.id === n.parent) || {}).name || n.parent} › ${n.name}` })),
      validate: (v, all) => {
        const ns = (nodes || []).find(n => n.id === v)
        return ns && (all.rw || []).includes(ns.parent) ? null : 'Choose a schema of a read/write catalog'
      } },
    { name: 'members', label: 'Members', type: 'multiselect', options: who },
    { name: 'grant_runs_read', label: 'Grant read', type: 'checkbox', default: true,
      checkboxLabel: 'Grant read on the runs schema to these members' },
    { name: 'admins', label: 'Workspace admins', type: 'multiselect', options: who },
  ]
}

export function workspaceBody(v) {
  return {
    name: v.name.trim(), description: (v.description || '').trim(),
    bindings: [...(v.rw || []).map(c => ({ catalog: c, access: 'read_write' })), ...(v.ro || []).map(c => ({ catalog: c, access: 'read_only' }))],
    runs_schema_id: v.runs_schema_id || null, members: v.members || [], admins: v.admins || [],
    grant_runs_read: !!v.grant_runs_read,
    ...(v.department_id ? { department_id: v.department_id } : {}),
  }
}

function WorkspacesTable() {
  const navigate = useNavigate()
  const reloadWorkspaces = useStore(s => s.reloadWorkspaces)
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.workspaces(), [])
  const [creating, setCreating] = useState(null)
  const [prepError, setPrepError] = useState('')
  const [query, setQuery] = useSearchParams()
  const open = () => {
    setPrepError('')
    Promise.all([r1Api.tree(), accountApi.principals(), accountApi.departments()]).then(([nodes, principals, departments]) => setCreating({ nodes, principals, departments }))
      .catch(e => setPrepError(e.message))
  }
  // /account/workspaces?new=1 (the switcher's New workspace) opens the dialog once, then drops the flag from the address.
  useEffect(() => {
    if (query.get('new') !== '1') return
    setQuery(q => { const n = new URLSearchParams(q); n.delete('new'); return n }, { replace: true })
    open()
  }, [])
  const rows = (data || []).map(w => ({ ...w, catalogs: Array.isArray(w.bindings) ? w.bindings.length : w.catalogs }))
  // Only the placeholder (the default workspace) exists: offer the sample organization as a way to see how the levels fit together.
  const onlyPlaceholder = !!data && data.filter(x => (x.status || 'active') === 'active').every(x => x.id === 'ws_default')
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: w => <span className="text-gray-200">{w.name} <SampleBadge kind="workspaces" id={w.id} /></span> },
    { key: 'level', label: 'Level', render: () => <LevelChip level="workspace" /> },
    { key: 'department_name', label: 'Department', sortable: true, render: w => w.department_name || <span className="text-gray-600">—</span> },
    { key: 'members', label: 'Members', sortable: true, align: 'right' },
    { key: 'catalogs', label: 'Catalogs', sortable: true, align: 'right' },
    { key: 'tokens', label: 'Tokens', sortable: true, align: 'right' },
    { key: 'runs_30d', label: 'Runs (30 d)', sortable: true, align: 'right', render: w => (w.runs_30d ?? 0).toLocaleString() },
    { key: 'created_at', label: 'Created', sortable: true, render: w => day(w.created_at) },
    { key: 'status', label: 'Status', sortable: true, render: w => <StatusBadge status={w.status || 'active'} /> },
    { key: 'tree', label: 'Tree', render: w => <Link to={`/account/organization?node=${encodeURIComponent(w.id)}`} className="text-cyan-300 hover:underline" data-testid="open-in-tree">Open in tree</Link> },
    { key: 'view_as', label: 'View as', render: w => (w.status || 'active') === 'active' ? <ViewAsButton target={{ kind: 'workspace_admin', workspace: w.id }} label={`View as admin of ${w.name}`} /> : null },
  ]
  return (
    <div className="space-y-4" data-testid="account-workspaces">
      <PageHeader title="Workspaces">
        <button type="button" className={BTN} onClick={open}>+ Create workspace</button>
      </PageHeader>
      <LocalInstallBanner />
      {prepError && <Alert>{prepError}</Alert>}
      {onlyPlaceholder ? <SampleOrgCard compact onChanged={() => { reload(); reloadWorkspaces() }} /> : null}
      <SplitByClientCard onChanged={reload} />
      <ClientRouting />
      <DataTable columns={columns} rows={rows} loading={loading} error={error} testid="workspaces-table"
        search={{ placeholder: 'Search workspaces…', fields: ['name', 'id', 'description', 'department_name'] }}
        filters={[{ key: 'status', label: 'Status', default: 'active', options: [{ value: 'active', label: 'Active' }, { value: 'archived', label: 'Archived' }] }]}
        defaultSort={{ key: 'name', dir: 'asc' }} onRowClick={w => navigate(`/account/workspaces/${w.id}`)}
        empty={{ title: 'No workspaces', body: 'Create one per team: it binds catalogs, holds members and issues tokens.' }} />
      {creating && (
        <CreateDialog title="Create workspace" wide note="A name must be unique in the organization."
          fields={workspaceFields(creating.nodes, creating.principals, data, creating.departments)}
          onSubmit={v => accountApi.createWorkspace(workspaceBody(v))}
          onClose={out => {
            setCreating(null)
            if (out) {
              reload()
              reloadWorkspaces()
              const id = out.id || out.workspace_id
              if (id) navigate(`/account/workspaces/${id}`)
            }
          }} />
      )}
    </div>
  )
}

export default function Workspaces() {
  return <AccountGate><WorkspacesTable /></AccountGate>
}
