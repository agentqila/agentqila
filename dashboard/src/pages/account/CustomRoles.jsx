import { useMemo, useState } from 'react'
import Modal from '../../components/ds/Modal'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import useLoad from '../../components/ds/useLoad'
import { isScopeChange } from '../../api'
import { accountApi, customRolesApi, r1Api } from '../../workspaceApi'
import {
  LEVELS, LEVEL_LABEL, LEVEL_HELP, actionGroups, assignBody, assignProblem, assignableRoles, assignmentRows, builtinRows,
  draftProblem, emptyDraft, nodeOptions, refusalText, roleBody, roleRows, setLevel, toggleAction,
} from '../../ds/customRoles'
import { principalOptions } from './common'

const INPUT = 'bg-white/5 border border-white/20 rounded px-2 py-1 text-xs text-gray-200 disabled:opacity-50'
const BTN = 'px-2 py-0.5 rounded bg-white/5 border border-white/15 cc-text-meta font-mono text-gray-300 hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed'
const PRIMARY = 'px-3 py-1 rounded border border-cyan-400/40 text-xs text-cyan-300 hover:bg-cyan-400/10 disabled:opacity-40 disabled:cursor-not-allowed'
const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'

const failure = e => (e && e.status ? refusalText(e.message) : (e && e.message) || 'The change failed')

// The role builder: name, description, level (a dropdown), and the actions grouped by the level they work at. An action
// the server will not put in a custom role (stored content above all) is shown disabled with the reason.
export function RoleBuilder({ catalog, draft, onChange, onSave, onCancel, busy, error }) {
  const groups = actionGroups(catalog.actions, draft.level, draft.actions)
  const problem = draftProblem(draft)
  const editing = !!draft.id
  return (
    <form className="space-y-3 border border-white/10 rounded-lg p-4" data-testid="role-builder"
      onSubmit={e => { e.preventDefault(); if (!problem && !busy) onSave() }}>
      <h2 className="text-sm font-bold text-gray-200">{editing ? `Edit ${draft.name || 'role'}` : 'New custom role'}</h2>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="text-xs text-gray-400 space-y-1 block">Name
          <input className={`${INPUT} w-full`} value={draft.name} maxLength={64} data-testid="role-name"
            onChange={e => onChange({ ...draft, name: e.target.value })} placeholder="Security reviewer" autoComplete="off" />
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">Level
          <select className={`${INPUT} w-full`} value={draft.level} data-testid="role-level"
            onChange={e => onChange(setLevel(draft, e.target.value, catalog.actions))}>
            {(catalog.levels || LEVELS).map(l => <option key={l} value={l}>{LEVEL_LABEL[l] || l}</option>)}
          </select>
          <span className="block cc-text-meta text-gray-500">{LEVEL_HELP[draft.level]}</span>
        </label>
      </div>
      <label className="text-xs text-gray-400 space-y-1 block">Description
        <input className={`${INPUT} w-full`} value={draft.description} maxLength={500} data-testid="role-description"
          onChange={e => onChange({ ...draft, description: e.target.value })} autoComplete="off" />
      </label>
      <fieldset className="space-y-3" data-testid="role-actions">
        <legend className="text-xs text-gray-400">Actions this role allows</legend>
        {groups.map(g => (
          <div key={g.level} data-testid={`role-actions-${g.level}`}>
            <h3 className="text-cyan-300 font-mono text-xs">{g.label}</h3>
            <ul className="mt-1 space-y-0.5">
              {g.rows.map(a => (
                <li key={a.id} className="text-xs">
                  <label className={`flex items-start gap-2 ${a.disabled ? 'opacity-60' : ''}`} title={a.reason || undefined}>
                    <input type="checkbox" checked={a.checked && !a.disabled} disabled={a.disabled} data-testid={`action-${a.id}`}
                      onChange={e => onChange(toggleAction(draft, a.id, e.target.checked))} />
                    <span><span className="font-mono text-gray-300">{a.id}</span> <span className="text-gray-400">{a.summary}</span>
                      {a.reason ? <span className="block cc-text-meta text-amber-300" data-testid={`action-reason-${a.id}`}>{a.reason}</span> : null}
                    </span>
                  </label>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </fieldset>
      <p className="cc-text-meta text-gray-500">A role never gives more than the person's organization role allows, and never gives access to stored content.</p>
      {error ? <Alert>{error}</Alert> : null}
      <div className="flex gap-2">
        <button type="submit" className={PRIMARY} disabled={!!problem || busy} title={problem || undefined} data-testid="role-save">{editing ? 'Save role' : 'Create role'}</button>
        <button type="button" className={BTN} onClick={onCancel}>Cancel</button>
        {problem ? <span className="cc-text-meta text-gray-500 self-center" data-testid="role-problem">{problem}</span> : null}
      </div>
    </form>
  )
}

// The custom roles and the built-in templates: assignment counts, edit, delete (off while assigned, with the reason), assign.
export function CustomRolesList({ roles, builtin, onEdit, onDelete, onAssign }) {
  const rows = roleRows(roles)
  const tmpl = builtinRows(builtin).filter(b => b.template)
  return (
    <div className="space-y-3" data-testid="custom-roles-list">
      <table className="w-full text-xs">
        <thead><tr><th className={TH}>Role</th><th className={TH}>Level</th><th className={TH}>Actions</th><th className={TH}>Assignments</th><th className={TH}></th></tr></thead>
        <tbody>
          {tmpl.map(b => (
            <tr key={b.id} className="border-t border-white/5" data-testid={`builtin-${b.id}`}>
              <td className={TD}><span className="text-gray-200">{b.name}</span> <span className="badge badge-info" title="Built in: cannot be changed">Built-in template</span>
                <div className="text-gray-500">{b.summary}</div></td>
              <td className={TD}>{b.levelLabel}</td>
              <td className={`${TD} text-gray-500`}>Manage on the namespace's assets, grants and settings; never stored content</td>
              <td className={TD}>—</td>
              <td className={TD}><button type="button" className={BTN} onClick={() => onAssign(b.id)}>Assign</button></td>
            </tr>
          ))}
          {rows.map(r => (
            <tr key={r.id} className="border-t border-white/5" data-testid={`custom-role-${r.id}`}>
              <td className={TD}><span className="text-gray-200">{r.name}</span>{r.description ? <div className="text-gray-500">{r.description}</div> : null}</td>
              <td className={TD}>{r.levelLabel}</td>
              <td className={`${TD} font-mono text-gray-400`}>{r.actions.join(', ')}</td>
              <td className={TD} data-testid={`assigned-${r.id}`}>{r.assignedText}</td>
              <td className={`${TD} whitespace-nowrap space-x-1`}>
                <button type="button" className={BTN} onClick={() => onAssign(r.id)}>Assign</button>
                <button type="button" className={BTN} onClick={() => onEdit(r)}>Edit</button>
                <button type="button" className={BTN} disabled={!r.canDelete} title={r.deleteReason || undefined} onClick={() => onDelete(r)} data-testid={`delete-${r.id}`}>Delete</button>
              </td>
            </tr>
          ))}
          {!rows.length ? <tr><td colSpan={5} className="py-3 text-gray-500" data-testid="custom-roles-empty">No custom roles yet. Create one to give a narrower set of actions than a built-in role.</td></tr> : null}
        </tbody>
      </table>
    </div>
  )
}

// The assign dialog: a role, a person or group, and the node the role's level names (all dropdowns).
export function AssignDialog({ roles, builtin, principals, lookups, initialRole, onAssign, onClose }) {
  const choices = assignableRoles(roles, builtin)
  const [f, setF] = useState(() => {
    const role = initialRole || (choices[0] && choices[0].value) || ''
    return { role, level: (choices.find(c => c.value === role) || {}).level || 'org', principal: '', node: '' }
  })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const who = principalOptions(principals)
  const nodes = nodeOptions(f.level, lookups)
  const problem = assignProblem(f)
  const pickRole = role => setF({ ...f, role, level: (choices.find(c => c.value === role) || {}).level || 'org', node: '' })
  const go = async e => {
    e.preventDefault()
    if (problem || busy) return
    setBusy(true); setError('')
    try { await onAssign(assignBody(f)); onClose(true) } catch (x) { if (!isScopeChange(x)) setError(failure(x)); setBusy(false) }
  }
  return (
    <Modal title="Assign a role" onClose={() => onClose(false)} testid="assign-dialog">
      <form className="p-5 space-y-3" onSubmit={go}>
        <label className="text-xs text-gray-400 space-y-1 block">Role
          <select className={`${INPUT} w-full`} value={f.role} onChange={e => pickRole(e.target.value)} data-testid="assign-role">
            {choices.map(c => <option key={c.value} value={c.value}>{c.label}</option>)}
          </select>
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">Person or group
          <select className={`${INPUT} w-full`} value={f.principal} onChange={e => setF({ ...f, principal: e.target.value })} data-testid="assign-principal">
            <option value="">Choose…</option>
            {who.map(p => <option key={p.value} value={p.value}>{p.label}</option>)}
          </select>
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">{LEVEL_LABEL[f.level] || 'Where'}
          <select className={`${INPUT} w-full`} value={f.node} onChange={e => setF({ ...f, node: e.target.value })} data-testid="assign-node">
            <option value="">Choose…</option>
            {nodes.map(n => <option key={n.value} value={n.value}>{n.label}</option>)}
          </select>
          <span className="block cc-text-meta text-gray-500">{LEVEL_HELP[f.level]}</span>
        </label>
        {error ? <Alert>{error}</Alert> : null}
        <div className="flex gap-2">
          <button type="submit" className={PRIMARY} disabled={!!problem || busy} title={problem || undefined} data-testid="assign-save">Assign</button>
          <button type="button" className={BTN} onClick={() => onClose(false)}>Cancel</button>
        </div>
      </form>
    </Modal>
  )
}

export function AssignmentsTable({ rows, onRemove }) {
  const list = assignmentRows(rows)
  if (!list.length) return <p className="text-xs text-gray-500" data-testid="assignments-empty">No custom role is assigned yet.</p>
  return (
    <table className="w-full text-xs" data-testid="assignments-table">
      <thead><tr><th className={TH}>Who</th><th className={TH}>Role</th><th className={TH}>Where</th><th className={TH}>Assigned</th><th className={TH}></th></tr></thead>
      <tbody>
        {list.map(a => (
          <tr key={a.id} className="border-t border-white/5" data-testid={`assignment-${a.id}`}>
            <td className={TD}><span className="text-gray-200">{a.who}</span> <span className="text-gray-600">{a.whoKind}</span></td>
            <td className={TD}>{a.role}</td>
            <td className={TD}>{a.where}</td>
            <td className={`${TD} text-gray-500`}>{a.by}{a.at ? ` · ${a.at}` : ''}</td>
            <td className={TD}><button type="button" className={BTN} onClick={() => onRemove(a)} data-testid={`remove-${a.id}`}>Remove</button></td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export default function CustomRolesSection() {
  const [{ data, loading, error }, reload] = useLoad(() => customRolesApi.list(), [])
  const [{ data: assigned }, reloadAssigned] = useLoad(() => customRolesApi.assignments(), [])
  const [{ data: lookups }] = useLoad(() => Promise.all([accountApi.departments(), accountApi.workspaces(), r1Api.tree(), accountApi.principals()])
    .then(([departments, workspaces, nodes, principals]) => ({ departments, workspaces, nodes, principals })), [])
  const [draft, setDraft] = useState(null)
  const [busy, setBusy] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [assign, setAssign] = useState(null) // the role id the dialog starts on
  const [removing, setRemoving] = useState(null)
  const [deleting, setDeleting] = useState(null)
  const [notice, setNotice] = useState('')
  const lk = useMemo(() => ({ departments: lookups?.departments, workspaces: lookups?.workspaces, nodes: lookups?.nodes }), [lookups])
  const refresh = () => { reload(); reloadAssigned() }
  const save = async () => {
    setBusy(true); setSaveError('')
    try {
      if (draft.id) await customRolesApi.update(draft.id, roleBody(draft)); else await customRolesApi.create(roleBody(draft))
      setDraft(null); setNotice(draft.id ? 'Role saved.' : 'Role created.'); refresh()
    } catch (e) {
      if (!isScopeChange(e)) setSaveError(failure(e))
    } finally { setBusy(false) }
  }
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <p className="text-xs text-gray-500" role="status">Loading…</p>
  if (!data) return null
  return (
    <section className="space-y-4" data-testid="custom-roles">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-sm font-bold text-gray-200">Custom roles</h2>
        <div className="flex gap-2">
          <button type="button" className={PRIMARY} onClick={() => { setNotice(''); setSaveError(''); setDraft(emptyDraft()) }} data-testid="new-role">New role</button>
          <button type="button" className={BTN} onClick={() => setAssign('')} data-testid="open-assign">Assign…</button>
        </div>
      </div>
      <p className="text-xs text-gray-500">A custom role is a named set of actions from the registry, at one level. It adds to what a person's built-in roles give, never past their organization role, and never includes stored content.</p>
      <p className="text-xs text-yellow-300" role="status" data-testid="roles-enforcement-scope">Enforced today on the delegated admin routes (departments, delegations and their reads). Pages that depend on workspace membership, namespace-level roles and the coarse role check still follow built-in roles only, so an assignment there shows in effective access but does not open the page.</p>
      {notice ? <p className="text-xs text-emerald-300" role="status" data-testid="roles-notice">{notice}</p> : null}
      {draft ? <RoleBuilder catalog={data} draft={draft} onChange={setDraft} onSave={save} onCancel={() => setDraft(null)} busy={busy} error={saveError} /> : null}
      <CustomRolesList roles={data.roles} builtin={data.builtin}
        onEdit={r => { setNotice(''); setSaveError(''); setDraft(emptyDraft(r)) }} onDelete={setDeleting} onAssign={setAssign} />
      <div className="space-y-1">
        <h3 className="text-sm font-bold text-gray-200">Assignments</h3>
        <AssignmentsTable rows={assigned} onRemove={setRemoving} />
      </div>
      {assign !== null ? (
        <AssignDialog roles={data.roles} builtin={data.builtin} principals={lookups?.principals} lookups={lk} initialRole={assign}
          onAssign={body => customRolesApi.assign(body)} onClose={ok => { setAssign(null); if (ok) { setNotice('Role assigned.'); refresh() } }} />
      ) : null}
      {removing ? (
        <ConfirmDialog title="Remove this assignment?" danger confirmLabel="Remove"
          body={`${removing.who} will no longer hold ${removing.role} (${removing.where}).`}
          onConfirm={() => customRolesApi.unassign(removing.id)} onClose={out => { setRemoving(null); if (out) { setNotice('Assignment removed.'); refresh() } }} />
      ) : null}
      {deleting ? (
        <ConfirmDialog title={`Delete ${deleting.name}?`} danger confirmLabel="Delete"
          body="The role is not assigned to anyone. This cannot be undone."
          onConfirm={() => customRolesApi.remove(deleting.id).catch(e => { throw new Error(failure(e)) })}
          onClose={out => { setDeleting(null); if (out) { setNotice('Role deleted.'); refresh() } }} />
      ) : null}
    </section>
  )
}
