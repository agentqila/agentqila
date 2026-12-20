import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import useLoad from '../../components/ds/useLoad'
import { BTN, day } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { AccountGate, PageHeader } from './common'
import LevelChip, { useScopedLevels } from '../../components/ds/LevelChip'
import ScopeFilters, { ScopeChips, useScopeFilter } from '../../components/ds/ScopeFilters'
import { levelOfRow } from '../../ds/levelChip'
import { keepMatches, scopeSortText } from '../../ds/scopeFilter'

function GroupsTable() {
  const navigate = useNavigate()
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.principals({ kind: 'group' }), [])
  const [creating, setCreating] = useState(false)
  const { filter, set: setScope } = useScopeFilter()
  const { levels, loading: levelsLoading, error: levelsError, settling } = useScopedLevels(filter)
  const rows = keepMatches(data || [], levels).map(g => ({ ...g, workspaceText: scopeSortText(levels, 'groups', g.id, 'workspace'), departmentText: scopeSortText(levels, 'groups', g.id, 'department') }))
  const columns = [
    { key: 'display_name', label: 'Name', sortable: true, render: g => <span className="text-gray-200">{g.display_name}</span> },
    { key: 'id', label: 'Id', render: g => <span className="font-mono text-gray-400">{g.id}</span> },
    { key: 'members', label: 'Members', sortable: true, align: 'right' },
    { key: 'level', label: 'Level', render: g => { const l = levelOfRow(levels, 'groups', g.id); return l ? <LevelChip level={l.key} detail={l.detail} /> : <span className="text-gray-600">—</span> } },
    { key: 'workspaceText', label: 'Workspace', sortable: true, render: g => <ScopeChips levels={levels} kind="groups" id={g.id} dimension="workspace" /> },
    { key: 'departmentText', label: 'Department', sortable: true, render: g => <ScopeChips levels={levels} kind="groups" id={g.id} dimension="department" /> },
    { key: 'created_at', label: 'Created', sortable: true, render: g => day(g.created_at) },
  ]
  const taken = new Set((data || []).map(g => String(g.display_name).toLowerCase()))
  return (
    <div className="space-y-4" data-testid="account-groups">
      <PageHeader title="Groups">
        <button type="button" className={BTN} onClick={() => setCreating(true)}>+ Create group</button>
      </PageHeader>
      <ScopeFilters levels={levels} loading={levelsLoading} error={levelsError} filter={filter} onChange={setScope} />
      <DataTable columns={columns} rows={data ? rows : data} loading={loading || settling} error={error}
        search={{ placeholder: 'Search groups…', fields: ['display_name', 'id'] }}
        defaultSort={{ key: 'display_name', dir: 'asc' }} onRowClick={g => navigate(`/account/groups/${g.id}`)}
        empty={filter.workspaces.length || filter.departments.length ? undefined : { title: 'No groups', body: 'A group adds many users to a workspace or a grant at once.' }} />
      {creating && (
        <CreateDialog title="Create group" note="A group name must be unique."
          fields={[{ name: 'name', label: 'Name', type: 'text', required: true, placeholder: 'finance-team',
            validate: v => (taken.has(v.trim().toLowerCase()) ? 'A group with this name exists' : null) }]}
          onSubmit={v => accountApi.createGroup(v.name.trim())}
          onClose={out => { setCreating(false); if (out) { reload(); const id = out.id || out.group_id; if (id) navigate(`/account/groups/${id}`) } }} />
      )}
    </div>
  )
}

export default function Groups() {
  return <AccountGate><GroupsTable /></AccountGate>
}
