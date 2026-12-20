import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import useLoad from '../../components/ds/useLoad'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { useStore } from '../../store'
import { AccountGate, principalOptions } from './common'
import Alert from '../../components/ds/Alert'

function Members({ group, principals, onChanged }) {
  const [adding, setAdding] = useState(false)
  const [removing, setRemoving] = useState(null)
  const [msg, setMsg] = useState('')
  const members = group.members
  const columns = [
    { key: 'display_name', label: 'Name', sortable: true },
    { key: 'id', label: 'Id', render: m => <span className="font-mono text-gray-400">{m.id}</span> },
    { key: 'kind', label: 'Kind' },
    { key: '_actions', label: '', align: 'right', render: m => (
      <button type="button" className="text-[11px] font-mono text-red-300" onClick={() => setRemoving(m)}>Remove</button>) },
  ]
  const options = principalOptions(principals, ['user']).filter(o => !(members || []).some(m => m.id === o.value))
  return (
    <div className="space-y-3">
      {msg && <p className="text-xs text-emerald-300" role="status">{msg}</p>}
      {members === null
        ? <p className="text-xs text-gray-500">This server does not list a group's members; adding and removing still work.</p>
        : <DataTable columns={columns} rows={members} search={{ placeholder: 'Search members…', fields: ['display_name', 'id'] }}
            defaultSort={{ key: 'display_name', dir: 'asc' }} empty={{ title: 'No members yet' }} />}
      <button type="button" className={BTN} onClick={() => setAdding(true)}>+ Add member</button>
      {adding && (
        <CreateDialog title="Add to group" submitLabel="Add"
          fields={[{ name: 'principal', label: 'Users', type: 'multiselect', required: true, options }]}
          onSubmit={async v => { for (const p of v.principal) await accountApi.addGroupMember(group.id, p); return { ok: true } }}
          onClose={out => { setAdding(false); if (out) { setMsg('Members added'); onChanged() } }} />
      )}
      {removing && (
        <ConfirmDialog title="Remove from group" danger confirmLabel="Remove"
          body={<>Remove <b>{removing.display_name}</b> from <b>{group.display_name}</b>? Access that came through the group ends on every proxy.</>}
          onConfirm={() => accountApi.removeGroupMember(group.id, removing.id)}
          onClose={out => { setRemoving(null); if (out) { setMsg('Removed'); onChanged() } }} />
      )}
    </div>
  )
}

function Detail() {
  const { grp } = useParams()
  const navigate = useNavigate()
  const setCrumbName = useStore(s => s.setCrumbName)
  // The group's own read (when the server has one), else its row of the principals list with no member list.
  const [{ data: group, error, loading }, reload] = useLoad(() => accountApi.group(grp).catch(() =>
    accountApi.principals({ kind: 'group' }).then(ps => {
      const g = ps.find(p => p.id === grp)
      if (!g) throw new Error('group not found')
      return { ...g, members: null }
    })), [grp])
  const [{ data: principals }] = useLoad(() => accountApi.principals({ kind: 'user' }), [])
  const [renaming, setRenaming] = useState(false)
  const [deleting, setDeleting] = useState(false)
  useEffect(() => { setCrumbName(group && group.display_name); return () => setCrumbName(null) }, [group && group.display_name])
  if (error) return <Alert>{error}</Alert>
  if (loading && !group) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!group) return null
  return (
    <>
      <DetailPage testid="account-group" title={group.display_name} subtitle={group.id}
        actions={[{ label: 'Rename', onClick: () => setRenaming(true) }, { label: 'Delete', danger: true, onClick: () => setDeleting(true) }]}
        tabs={[{ id: 'members', label: 'Members', render: () => <Members group={group} principals={principals} onChanged={reload} /> }]} tab="members" />
      {renaming && (
        <CreateDialog title="Rename group" submitLabel="Save" values={{ name: group.display_name }}
          fields={[{ name: 'name', label: 'Name', type: 'text', required: true }]}
          onSubmit={v => accountApi.renameGroup(group.id, v.name.trim())}
          onClose={out => { setRenaming(false); if (out) reload() }} />
      )}
      {deleting && (
        <ConfirmDialog title="Delete group" danger confirmLabel="Delete"
          body={<>Delete <b>{group.display_name}</b>? Its workspace memberships and grants end on every proxy.</>}
          onConfirm={() => accountApi.deleteGroup(group.id)}
          onClose={out => { setDeleting(false); if (out) navigate('/account/groups') }} />
      )}
    </>
  )
}

export default function GroupDetail() {
  return <AccountGate><Detail /></AccountGate>
}
