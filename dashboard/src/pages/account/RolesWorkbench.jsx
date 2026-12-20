import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import useLoad from '../../components/ds/useLoad'
import { isScopeChange } from '../../api'
import { accountApi, customRolesApi, r1Api } from '../../workspaceApi'
import { fetchPageList } from '../../ds/widgetEditApi'
import { useStore } from '../../store'
import { startPreview } from '../../ds/roleViewSession'
import {
  CELL_TEXT, LEVEL_HELP, LEVEL_LABEL, OWNER_LABEL, assignableCustom, diffDraft, draftFromRole, draftFromTemplate, draftProblem, editorGroups, effectLines,
  emptyDraft, heldBy, historyRows, matrixModel, ownerKindsFor, profileConflicts, profileOptions, refusalText, roleBodyV2, roleRows, toggleCapability,
} from '../../ds/roleViews'
import { AssignDialog, AssignmentsTable } from './CustomRoles'

const INPUT = 'bg-white/5 border border-white/20 rounded px-2 py-1 text-xs text-gray-200 disabled:opacity-50'
const BTN = 'px-2 py-0.5 rounded bg-white/5 border border-white/15 cc-text-meta font-mono text-gray-300 hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed'
const PRIMARY = 'px-3 py-1 rounded border border-cyan-400/40 text-xs text-cyan-300 hover:bg-cyan-400/10 disabled:opacity-40 disabled:cursor-not-allowed'
const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'

/** The sentence for a failed call: a refusal code with the permission it names, else the message. */
export const failure = (e) => (e && e.status ? refusalText(e.message, (e.body) || {}) : (e && e.message) || 'The change failed')

// ---------------------------------------------------------------- list

/** Presets and custom roles in one table: owner, level, version, permissions, users, status; row actions. */
export function RolesTable({ rows, onOpen, onDuplicate, onHistory, onArchive, onRestore, onDelete, onAssign, onPreview, canPreview }) {
  if (!rows.length) return <p className="text-xs text-gray-500" data-testid="roles-empty">No roles yet. Create one from a preset or from scratch.</p>
  return (
    <table className="w-full text-xs" data-testid="roles-table">
      <thead><tr>
        <th className={TH}>Role</th><th className={TH}>Owner</th><th className={TH}>Level</th><th className={TH}>Version</th>
        <th className={TH}>Permissions</th><th className={TH}>People</th><th className={TH}>Status</th><th className={TH}></th>
      </tr></thead>
      <tbody>
        {rows.map(r => (
          <tr key={r.id} className="border-t border-white/5" data-testid={`role-row-${r.id}`}>
            <td className={TD}><span className="text-gray-200">{r.name}</span> {r.kind === 'preset' ? <span className="badge badge-info" title="Built in: read-only, duplicate it to change a copy">Built-in</span> : null}
              {r.description ? <div className="text-gray-500">{r.description}</div> : null}</td>
            <td className={TD}>{r.owner}</td>
            <td className={TD}>{r.levelLabel}</td>
            <td className={TD}>{r.version == null ? '—' : `v${r.version}`}</td>
            <td className={TD} data-testid={`caps-${r.id}`}>{r.caps}</td>
            <td className={TD} data-testid={`users-${r.id}`}>{r.usersText}</td>
            <td className={TD}>{r.status === 'archived' ? <span className="badge badge-warn">Archived</span> : (r.status === 'preset' ? <span className="text-gray-500">Built in</span> : <span className="text-emerald-300">Active</span>)}</td>
            <td className={`${TD} whitespace-nowrap space-x-1`}>
              <button type="button" className={BTN} onClick={() => onOpen(r)} data-testid={`open-${r.id}`}>{r.canEdit ? 'Edit' : 'View'}</button>
              <button type="button" className={BTN} onClick={() => onDuplicate(r)} data-testid={`duplicate-${r.id}`}>Duplicate</button>
              {r.kind === 'custom' ? <button type="button" className={BTN} onClick={() => onHistory(r)} data-testid={`history-${r.id}`}>History</button> : null}
              {r.kind === 'custom' && r.canEdit ? <button type="button" className={BTN} onClick={() => onAssign(r.id)} data-testid={`assign-${r.id}`}>Assign</button> : null}
              {r.kind === 'custom' ? (r.status === 'archived'
                ? <button type="button" className={BTN} onClick={() => onRestore(r)} data-testid={`restore-${r.id}`}>Restore</button>
                : <button type="button" className={BTN} onClick={() => onArchive(r)} data-testid={`archive-${r.id}`}>Archive</button>) : null}
              {r.kind === 'custom' ? <button type="button" className={BTN} disabled={!r.canDelete} title={r.deleteReason || undefined} onClick={() => onDelete(r)} data-testid={`delete-${r.id}`}>Delete</button> : null}
              {canPreview ? <button type="button" className={BTN} onClick={() => onPreview(r)} data-testid={`preview-${r.id}`} title="See the dashboard as this role sees it (read-only)">Preview as role</button> : null}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

// ---------------------------------------------------------------- editor

const toggleIn = (list, v, on) => (on ? [...new Set([...list, v])] : list.filter(x => x !== v))

/** A checkbox list for a fixed set of options (the multi-select of the profile fields). */
export function MultiSelect({ label, options, value, onChange, disabled, max, testid, help }) {
  const full = max != null && value.length >= max
  return (
    <fieldset className="space-y-1" data-testid={testid} disabled={disabled}>
      <legend className="text-xs text-gray-400">{label}{max != null ? <span className="text-gray-600"> (up to {max})</span> : null}</legend>
      {help ? <p className="cc-text-meta text-gray-500">{help}</p> : null}
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        {options.map(o => {
          const on = value.includes(o.value)
          return (
            <label key={o.value} className={`flex items-center gap-1.5 text-xs ${!on && full ? 'opacity-50' : ''}`}>
              <input type="checkbox" checked={on} disabled={disabled || (!on && full)} data-testid={`${testid}-${o.value}`} onChange={e => onChange(toggleIn(value, o.value, e.target.checked))} />
              <span className="text-gray-300">{o.label}</span>
            </label>
          )
        })}
        {!options.length ? <span className="text-xs text-gray-600">Nothing to choose yet: pick permissions first.</span> : null}
      </div>
    </fieldset>
  )
}

/** The unsaved-changes diff: permissions added and removed, the experience settings before and after. */
export function DiffPanel({ diff, conflicts }) {
  if (!diff.dirty) return <p className="cc-text-meta text-gray-500" data-testid="diff-clean">No unsaved changes.</p>
  const show = v => (Array.isArray(v) ? (v.length ? v.join(', ') : 'none') : (v || 'default'))
  return (
    <div className="space-y-1 text-xs" data-testid="role-diff">
      <h3 className="text-cyan-300 font-mono">Unsaved changes</h3>
      <ul className="space-y-0.5">
        {diff.added.map(c => <li key={`a-${c}`} className="text-emerald-300" data-testid={`diff-added-${c}`}>+ {c}</li>)}
        {diff.removed.map(c => <li key={`r-${c}`} className="text-red-300" data-testid={`diff-removed-${c}`}>- {c}</li>)}
        {diff.profile.map(p => <li key={p.field} className="text-gray-300" data-testid={`diff-profile-${p.field}`}>{p.field}: <span className="text-gray-500">{show(p.before)}</span> → {show(p.after)}</li>)}
        {diff.meta.map(m => <li key={m} className="text-gray-300">{m} changed</li>)}
      </ul>
      {conflicts.length ? <p className="text-amber-300" data-testid="diff-conflicts">The server will refuse this: {conflicts.map(c => `${c.field} names ${c.page}, which these permissions do not unlock`).join('; ')}.</p> : null}
    </div>
  )
}

/** The newer version someone else saved (409 version_conflict): keep my changes on top of it, or take theirs. */
export function ConflictNotice({ current, onTakeTheirs, onKeepMine }) {
  return (
    <div className="rounded border border-amber-500/40 bg-amber-500/[0.07] p-3 space-y-2 text-xs" role="alert" data-testid="role-conflict">
      <p className="text-amber-200">{refusalText('version_conflict')}{current ? ` (now version ${current.version}${current.updated_by ? `, by ${current.updated_by}` : ''})` : ''}. Nothing of yours was saved.</p>
      <div className="flex gap-2">
        <button type="button" className={BTN} onClick={onKeepMine} data-testid="conflict-keep">Keep my changes on top of their version</button>
        <button type="button" className={BTN} onClick={onTakeTheirs} data-testid="conflict-take">Load their version (drop mine)</button>
      </div>
    </div>
  )
}

/**
 * The role editor: name, description, level, owner (dropdowns); permissions as grouped checkboxes (the viewer's own limits greyed with
 * the server's reason); the experience profile as dropdowns and multi-selects from the schema; the diff, the server's effects
 * summary, Save and Reset.
 */
export function RoleEditor({ schema, draft, saved, onChange, onSave, onReset, onCancel, busy, error, conflict, onTakeTheirs, onKeepMine, effects, held, lookups, dashboards, readOnly, note, onNote }) {
  const groups = editorGroups(schema, draft, held)
  const opts = profileOptions(schema, draft.capabilities)
  const problem = draftProblem(draft)
  const diff = diffDraft(saved, draft)
  const conflicts = profileConflicts(schema, draft)
  const editing = !!draft.id
  const ownerKinds = ownerKindsFor(draft.level)
  const ownerNodes = draft.owner.kind === 'department' ? (lookups.departments || []) : (draft.owner.kind === 'workspace' ? (lookups.workspaces || []) : [])
  const setProfile = (patch) => onChange({ ...draft, profile: { ...draft.profile, ...patch } })
  const setNav = (patch) => setProfile({ nav: { ...draft.profile.nav, ...patch } })
  const disabled = !!readOnly
  const levelChange = (level) => {
    const kinds = ownerKindsFor(level)
    onChange({ ...draft, level, owner: kinds.includes(draft.owner.kind) ? draft.owner : { kind: 'org', id: '' } })
  }
  return (
    <form className="space-y-4 border border-white/10 rounded-lg p-4" data-testid="role-editor" onSubmit={e => { e.preventDefault(); if (!readOnly && !problem && !busy && diff.dirty) onSave() }}>
      <h2 className="text-sm font-bold text-gray-200">{readOnly ? `${draft.name} (read-only)` : (editing ? `Edit ${draft.name || 'role'}` : 'New role')}{draft.version ? <span className="ml-2 text-gray-500 font-normal">version {draft.version}</span> : null}</h2>
      {draft.legacy ? <p className="cc-text-meta text-gray-500" data-testid="role-legacy">This role also carries {draft.legacy} older action{draft.legacy === 1 ? '' : 's'} kept as they were; only an organization admin can change them.</p> : null}
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="text-xs text-gray-400 space-y-1 block">Name
          <input className={`${INPUT} w-full`} value={draft.name} maxLength={64} data-testid="role-name" disabled={disabled}
            onChange={e => onChange({ ...draft, name: e.target.value })} placeholder="Finance reviewer" autoComplete="off" />
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">Level
          <select className={`${INPUT} w-full`} value={draft.level} data-testid="role-level" disabled={disabled} onChange={e => levelChange(e.target.value)}>
            {(schema.levels || []).map(l => <option key={l} value={l}>{LEVEL_LABEL[l] || l}</option>)}
          </select>
          <span className="block cc-text-meta text-gray-500">{LEVEL_HELP[draft.level]}</span>
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">Owner
          <select className={`${INPUT} w-full`} value={draft.owner.kind} data-testid="role-owner-kind" disabled={disabled || editing}
            onChange={e => onChange({ ...draft, owner: { kind: e.target.value, id: '' } })}>
            {ownerKinds.map(k => <option key={k} value={k}>{OWNER_LABEL[k]}</option>)}
          </select>
          <span className="block cc-text-meta text-gray-500">Who may change this role: the organization's admins, or the admins of one department or workspace.</span>
        </label>
        {draft.owner.kind !== 'org' ? (
          <label className="text-xs text-gray-400 space-y-1 block">{OWNER_LABEL[draft.owner.kind]}
            <select className={`${INPUT} w-full`} value={draft.owner.id} data-testid="role-owner-id" disabled={disabled || editing} onChange={e => onChange({ ...draft, owner: { ...draft.owner, id: e.target.value } })}>
              <option value="">Choose…</option>
              {ownerNodes.map(n => <option key={n.id} value={n.id}>{n.name || n.id}</option>)}
            </select>
          </label>
        ) : null}
      </div>
      <label className="text-xs text-gray-400 space-y-1 block">Description
        <input className={`${INPUT} w-full`} value={draft.description} maxLength={500} data-testid="role-description" disabled={disabled} onChange={e => onChange({ ...draft, description: e.target.value })} autoComplete="off" />
      </label>

      <fieldset className="space-y-3" data-testid="role-permissions" disabled={disabled}>
        <legend className="text-xs text-gray-400">Permissions this role gives</legend>
        {groups.map(g => (
          <div key={g.id} data-testid={`perm-group-${g.id}`}>
            <h3 className="text-cyan-300 font-mono text-xs">{g.label}</h3>
            <ul className="mt-1 space-y-0.5">
              {g.rows.map(c => (
                <li key={c.id} className="text-xs">
                  <label className={`flex items-start gap-2 ${c.disabled ? 'opacity-60' : ''}`} title={c.reasonText || undefined}>
                    <input type="checkbox" checked={c.checked} disabled={disabled || c.disabled} data-testid={`perm-${c.id}`}
                      onChange={e => onChange({ ...draft, capabilities: toggleCapability(schema, draft.capabilities, c.id, e.target.checked) })} />
                    <span><span className="font-mono text-gray-300">{c.id}</span> <span className="text-gray-400">{c.summary}</span>
                      {c.sensitive ? <span className="ml-1 badge badge-warn" data-testid={`sensitive-${c.id}`} title="Gives access to more sensitive information">Sensitive</span> : null}
                      {c.needs.length ? <span className="block cc-text-meta text-gray-500">Also gives: {c.needs.join(', ')}</span> : null}
                      {c.reasonText ? <span className="block cc-text-meta text-amber-300" data-testid={`perm-reason-${c.id}`}>{c.reasonText}</span> : null}
                    </span>
                  </label>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </fieldset>

      <fieldset className="space-y-3 border-t border-white/10 pt-3" data-testid="role-profile" disabled={disabled}>
        <legend className="text-xs text-gray-400">Experience: what this role sees first (it only hides or reorders what its permissions allow)</legend>
        <div className="grid gap-3 sm:grid-cols-3">
          <label className="text-xs text-gray-400 space-y-1 block">Landing page
            <select className={`${INPUT} w-full`} value={draft.profile.landing} data-testid="profile-landing" onChange={e => setProfile({ landing: e.target.value })}>
              <option value="">First available page</option>
              {opts.pages.map(p => <option key={p.value} value={p.value}>{p.label}</option>)}
            </select>
          </label>
          <label className="text-xs text-gray-400 space-y-1 block">Density
            <select className={`${INPUT} w-full`} value={draft.profile.density} data-testid="profile-density" onChange={e => setProfile({ density: e.target.value })}>
              <option value="">Default (full)</option>
              {opts.density.map(d => <option key={d.value} value={d.value}>{d.label}</option>)}
            </select>
          </label>
          <label className="text-xs text-gray-400 space-y-1 block">Default dashboard
            <select className={`${INPUT} w-full`} value={draft.profile.dashboard} data-testid="profile-dashboard" onChange={e => setProfile({ dashboard: e.target.value })} disabled={!dashboards.length && !draft.profile.dashboard}>
              <option value="">None</option>
              {draft.profile.dashboard && !dashboards.some(d => d.value === draft.profile.dashboard) ? <option value={draft.profile.dashboard}>{draft.profile.dashboard}</option> : null}
              {dashboards.map(d => <option key={d.value} value={d.value}>{d.label}</option>)}
            </select>
          </label>
        </div>
        <MultiSelect label="Groups shown in the navigation" testid="profile-groups" options={opts.groups} value={draft.profile.nav.groups} onChange={v => setNav({ groups: v })}
          help="Leave all unticked to show every group. The order below is the order of the groups in the sidebar." />
        <MultiSelect label="Pinned pages" testid="profile-pinned" options={opts.pages} value={draft.profile.nav.pinned} max={opts.maxPinned} onChange={v => setNav({ pinned: v })} />
        <MultiSelect label="Hidden pages" testid="profile-hidden" options={opts.pages} value={draft.profile.nav.hidden} onChange={v => setNav({ hidden: v })}
          help="Hiding declutters the sidebar. It is not a security control: access is decided by the permissions." />
      </fieldset>

      {!readOnly ? <DiffPanel diff={diff} conflicts={conflicts} /> : null}
      {!readOnly && editing && diff.dirty ? (
        <div className="space-y-1 text-xs" data-testid="role-effects">
          <h3 className="text-cyan-300 font-mono">Effects</h3>
          {effects.loading ? <p className="text-gray-500" role="status">Checking who is affected…</p> : null}
          {effects.error ? <p className="text-red-300" data-testid="effects-refused">Would be refused: {effects.error}</p> : null}
          {effects.lines.length ? <ul className="space-y-0.5 text-gray-300">{effects.lines.map(l => <li key={l}>{l}</li>)}</ul> : null}
        </div>
      ) : null}
      {!readOnly && !editing ? <p className="cc-text-meta text-gray-500">A new role affects no one until it is assigned.</p> : null}
      <p className="cc-text-meta text-gray-500">A role never gives more than the person's organization role allows, and never gives access to stored content.</p>
      {!readOnly && editing ? (
        <label className="text-xs text-gray-400 space-y-1 block">Note for the history (optional)
          <input className={`${INPUT} w-full`} value={note} maxLength={200} data-testid="role-note" onChange={e => onNote(e.target.value)} autoComplete="off" />
        </label>
      ) : null}
      {conflict ? <ConflictNotice current={conflict} onTakeTheirs={onTakeTheirs} onKeepMine={onKeepMine} /> : null}
      {error ? <Alert testid="role-error">{error}</Alert> : null}
      <div className="flex gap-2 items-center">
        {!readOnly ? <button type="submit" className={PRIMARY} disabled={!!problem || busy || !diff.dirty} title={problem || (diff.dirty ? undefined : 'Nothing has changed')} data-testid="role-save">{editing ? 'Save changes' : 'Create role'}</button> : null}
        {!readOnly ? <button type="button" className={BTN} onClick={onReset} disabled={!diff.dirty} data-testid="role-reset">Reset</button> : null}
        <button type="button" className={BTN} onClick={onCancel} data-testid="role-close">{readOnly ? 'Close' : 'Cancel'}</button>
        {!readOnly && problem ? <span className="cc-text-meta text-gray-500" data-testid="role-problem">{problem}</span> : null}
      </div>
    </form>
  )
}

// ---------------------------------------------------------------- matrix and history

/** Permissions (rows, by group) against roles (columns). A cell button edits a custom role's permission; a table for screen readers. */
export function RoleMatrix({ model, onToggle }) {
  if (!model.columns.length) return <p className="text-xs text-gray-500" data-testid="matrix-empty">Pick at least one role to compare.</p>
  return (
    <div className="overflow-x-auto" data-testid="roles-matrix">
      <table className="text-xs w-full">
        <caption className="sr-only">Which role holds which permission. Built-in and archived roles are read-only.</caption>
        <thead><tr><th className={TH} scope="col">Permission</th>
          {model.columns.map(c => <th key={c.id} className={`${TH} text-center`} scope="col" data-testid={`matrix-col-${c.id}`}>{c.name}<div className="text-gray-600">{c.users} people</div></th>)}</tr></thead>
        {model.groups.map(g => (
          <tbody key={g.id} data-testid={`matrix-group-${g.id}`}>
            <tr><th colSpan={model.columns.length + 1} className="text-left text-cyan-300 font-mono py-1" scope="colgroup">{g.label}</th></tr>
            {g.rows.map(r => (
              <tr key={r.id} className="border-t border-white/5">
                <th scope="row" className="text-left font-normal py-1 pr-3"><span className="font-mono text-gray-300">{r.id}</span>{r.sensitive ? <span className="ml-1 badge badge-warn">Sensitive</span> : null}
                  <div className="text-gray-500">{r.summary}</div></th>
                {r.cells.map(c => (
                  <td key={c.role} className="text-center py-1" data-testid={`cell-${r.id}-${c.role}`} data-state={c.state}>
                    <button type="button" className={`${BTN} min-w-[2.5rem]`} disabled={!c.editable} title={c.reason || CELL_TEXT[c.state]} aria-label={`${r.id} in ${model.columns.find(x => x.id === c.role).name}: ${CELL_TEXT[c.state]}`}
                      aria-pressed={c.state !== 'none'} onClick={() => onToggle(c.role, r.id, c.state === 'none')}>
                      {c.state === 'granted' ? 'Yes' : (c.state === 'via' ? 'Via' : '—')}
                    </button>
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        ))}
      </table>
    </div>
  )
}

/** Versions of a role, newest first, with what each changed; Revert makes the old one a new version. */
export function HistoryPanel({ role, versions, loading, error, onRevert, onClose }) {
  const rows = historyRows(versions, role.version)
  return (
    <section className="space-y-2 border border-white/10 rounded-lg p-4" data-testid="role-history">
      <div className="flex items-center justify-between"><h2 className="text-sm font-bold text-gray-200">History of {role.name}</h2><button type="button" className={BTN} onClick={onClose} data-testid="history-close">Close</button></div>
      {loading ? <p className="text-xs text-gray-500" role="status">Loading…</p> : null}
      {error ? <Alert>{error}</Alert> : null}
      <ul className="space-y-1 text-xs">
        {rows.map(v => (
          <li key={v.version} className="flex items-start justify-between gap-3 border-t border-white/5 pt-1" data-testid={`version-${v.version}`}>
            <div><span className="text-gray-200">Version {v.version}</span> <span className="text-gray-500">{v.by} {v.at}</span>{v.isCurrent ? <span className="ml-2 badge badge-info">Current</span> : null}
              {v.note ? <div className="text-gray-500">{v.note}</div> : null}
              <div>{v.added.map(c => <span key={c} className="text-emerald-300 mr-2">+ {c}</span>)}{v.removed.map(c => <span key={c} className="text-red-300 mr-2">- {c}</span>)}{v.profile.map(c => <span key={c} className="text-gray-400 mr-2">{c} changed</span>)}</div></div>
            {!v.isCurrent ? <button type="button" className={BTN} onClick={() => onRevert(v)} data-testid={`revert-${v.version}`}>Revert to this</button> : null}
          </li>
        ))}
      </ul>
    </section>
  )
}

// ---------------------------------------------------------------- the page

const unwrapDash = (r) => (r && r.ok && r.data && Array.isArray(r.data.dashboards) ? r.data.dashboards.map(d => ({ value: d.id, label: d.title || d.name || d.id })) : [])

export default function RolesWorkbench() {
  const navigate = useNavigate()
  const view = useStore(s => s.roleView)
  const [{ data, loading, error }, reload] = useLoad(() => customRolesApi.list(), [])
  const [{ data: schema, error: schemaError }] = useLoad(() => customRolesApi.schema(), [])
  const [{ data: assigned }, reloadAssigned] = useLoad(() => customRolesApi.assignments(), [])
  const [{ data: lookups }] = useLoad(() => Promise.all([accountApi.departments(), accountApi.workspaces(), r1Api.tree(), accountApi.principals()])
    .then(([departments, workspaces, nodes, principals]) => ({ departments, workspaces, nodes, principals })), [])
  const [dashboards, setDashboards] = useState([])
  const [tab, setTab] = useState('list')
  const [draft, setDraft] = useState(null)
  const [saved, setSaved] = useState(null)
  const [readOnly, setReadOnly] = useState(false)
  const [busy, setBusy] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [conflict, setConflict] = useState(null)
  const [note, setNote] = useState('')
  const [effects, setEffects] = useState({ loading: false, error: '', lines: [] })
  const [assign, setAssign] = useState(null)
  const [removing, setRemoving] = useState(null)
  const [deleting, setDeleting] = useState(null)
  const [reverting, setReverting] = useState(null)
  const [historyOf, setHistoryOf] = useState(null)
  const [pickColumns, setPickColumns] = useState(null)
  const [notice, setNotice] = useState('')
  const [fail, setFail] = useState('')
  const canPreview = !!view && ((view.capabilities || []).includes('roles.manage') || view.org_role === 'admin')

  const rows = useMemo(() => (schema && data ? roleRows(schema.presets, data.roles) : []), [schema, data])
  const lk = useMemo(() => ({ departments: lookups?.departments, workspaces: lookups?.workspaces, nodes: lookups?.nodes }), [lookups])
  const refresh = () => { reload(); reloadAssigned() }
  const held = useMemo(() => heldBy(view), [view])
  const landing = draft && draft.profile.landing

  useEffect(() => {   // dashboards the role may be set to open (best effort: the widget dashboards may be off)
    if (!draft) return undefined
    let live = true
    fetchPageList(landing || 'overview').then(r => { if (live) setDashboards(unwrapDash(r)) }, () => { if (live) setDashboards([]) })
    return () => { live = false }
  }, [draft && draft.id, landing])

  // the server's dry run of the save: who is affected (debounced; only for an existing role with a valid, changed draft)
  const seq = useRef(0)
  useEffect(() => {
    if (!draft || !draft.id || readOnly || !saved) return undefined
    if (!diffDraft(saved, draft).dirty || draftProblem(draft)) { setEffects({ loading: false, error: '', lines: [] }); return undefined }
    const mine = ++seq.current
    setEffects(e => ({ ...e, loading: true }))
    const t = setTimeout(() => {
      customRolesApi.impact(draft.id, roleBodyV2(draft)).then(
        out => { if (mine === seq.current) setEffects({ loading: false, error: '', lines: effectLines(out.impact) }) },
        e => { if (mine === seq.current && !isScopeChange(e)) setEffects({ loading: false, error: e && e.status === 409 && e.message === 'version_conflict' ? refusalText('version_conflict') : failure(e), lines: [] }) })
    }, 350)
    return () => clearTimeout(t)
  }, [draft, saved, readOnly])

  const open = (d, ro = false) => { setNotice(''); setFail(''); setSaveError(''); setConflict(null); setNote(''); setEffects({ loading: false, error: '', lines: [] }); setDraft(d); setSaved(d); setReadOnly(ro) }
  const close = () => { setDraft(null); setSaved(null); setReadOnly(false); setConflict(null); setSaveError('') }
  const openRow = (r) => (r.kind === 'preset' ? open({ ...draftFromTemplate(r), name: r.name }, true) : open(draftFromRole(data.roles.find(x => x.id === r.id)), !r.canEdit))
  const duplicate = (r) => { const role = r.kind === 'custom' ? data.roles.find(x => x.id === r.id) : null; open(draftFromTemplate({ ...r, profile: role ? role.profile : null })); setReadOnly(false) }
  // a preset opened read-only keeps its name; the draft of a preset is only a view (never saved)
  const onSave = async () => {
    setBusy(true); setSaveError(''); setConflict(null)
    try {
      const body = roleBodyV2(draft, note)
      const out = draft.id ? await customRolesApi.updateV2(draft.id, body) : await customRolesApi.createV2(body)
      const lines = draft.id ? effectLines(out.impact) : []
      setNotice(draft.id ? `Role saved (version ${out.role && out.role.version}).${lines.length ? ` ${lines.join('; ')}.` : ''}` : 'Role created.')
      close(); refresh()
    } catch (e) {
      if (isScopeChange(e)) return
      if (e && e.status === 409 && e.message === 'version_conflict') setConflict((e.body && e.body.current) || { version: '?' })
      else setSaveError(failure(e))
    } finally { setBusy(false) }
  }
  const keepMine = () => { const theirs = draftFromRole(conflict); setDraft({ ...draft, version: theirs.version }); setSaved(theirs); setConflict(null) }
  const takeTheirs = () => { open(draftFromRole(conflict)) }

  const act = async (fn, okText) => {
    setFail(''); setNotice('')
    try { await fn(); setNotice(okText); refresh() } catch (e) { if (!isScopeChange(e)) setFail(failure(e)) }
  }
  const openHistory = async (r) => setHistoryOf({ role: data.roles.find(x => x.id === r.id), versions: [], loading: true, error: '' })
  useEffect(() => {
    if (!historyOf || !historyOf.loading) return undefined
    let live = true
    customRolesApi.history(historyOf.role.id).then(v => { if (live) setHistoryOf(h => h && { ...h, versions: v, loading: false }) },
      e => { if (live && !isScopeChange(e)) setHistoryOf(h => h && { ...h, loading: false, error: failure(e) }) })
    return () => { live = false }
  }, [historyOf && historyOf.role.id, historyOf && historyOf.loading])

  const onMatrixToggle = (roleId, capId, on) => {
    const base = draft && draft.id === roleId ? draft : null
    const role = data.roles.find(x => x.id === roleId)
    if (!role) return
    const d = base || draftFromRole(role)
    if (!base) { open(d) }
    setDraft({ ...d, capabilities: toggleCapability(schema, d.capabilities, capId, on) })
  }
  const columnIds = pickColumns || rows.slice(0, 6).map(r => r.id)
  const matrixRows = useMemo(() => rows.map(r => (draft && draft.id === r.id && !readOnly ? { ...r, capabilities: draft.capabilities } : r)), [rows, draft, readOnly])
  const preview = (r) => { if (startPreview(r.id, r.name)) navigate('/') }

  if (error) return <Alert>{error}</Alert>
  if (schemaError) return <Alert testid="roles-schema-error">{schemaError}</Alert>
  if ((loading && !data) || !schema) return <p className="text-xs text-gray-500" role="status" data-testid="roles-loading">Loading…</p>
  if (!data) return null
  return (
    <section className="space-y-4" data-testid="roles-workbench">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-gray-500 max-w-2xl">A role is a named set of permissions at one level. It adds to what a person's organization role gives, never past it, and never includes stored content. Built-in roles are read-only: duplicate one to change a copy.</p>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={PRIMARY} onClick={() => open(emptyDraft())} data-testid="new-role">New role</button>
          <label className="text-xs text-gray-400">
            <span className="sr-only">Create from preset</span>
            <select className={INPUT} value="" data-testid="from-preset" onChange={e => { const p = rows.find(r => r.id === e.target.value); if (p) open(draftFromTemplate(p)) }}>
              <option value="">Create from preset…</option>
              {rows.filter(r => r.kind === 'preset').map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
            </select>
          </label>
          <button type="button" className={BTN} onClick={() => setAssign('')} data-testid="open-assign">Assign…</button>
        </div>
      </div>
      {notice ? <p className="text-xs text-emerald-300" role="status" data-testid="roles-notice">{notice}</p> : null}
      {fail ? <Alert testid="roles-failure">{fail}</Alert> : null}
      {draft ? (
        <RoleEditor schema={schema} draft={draft} saved={saved} onChange={setDraft} onSave={onSave} onReset={() => setDraft(saved)} onCancel={close} busy={busy} error={saveError}
          conflict={conflict} onTakeTheirs={takeTheirs} onKeepMine={keepMine} effects={effects} held={held} lookups={lk} dashboards={dashboards} readOnly={readOnly} note={note} onNote={setNote} />
      ) : null}
      <div role="tablist" aria-label="Roles views" className="flex gap-1">
        {[['list', 'Roles'], ['matrix', 'Matrix']].map(([id, label]) => (
          <button key={id} type="button" role="tab" aria-selected={tab === id} data-testid={`roles-tab-${id}`} onClick={() => setTab(id)}
            className={`px-3 py-1 rounded text-xs border ${tab === id ? 'border-cyan-400/50 text-cyan-300' : 'border-white/10 text-gray-400'}`}>{label}</button>
        ))}
      </div>
      {tab === 'list' ? (
        <RolesTable rows={rows} onOpen={openRow} onDuplicate={duplicate} onHistory={openHistory} canPreview={canPreview} onPreview={preview} onAssign={setAssign}
          onArchive={r => act(() => customRolesApi.archive(r.id), `${r.name} archived.`)} onRestore={r => act(() => customRolesApi.restore(r.id), `${r.name} restored.`)} onDelete={setDeleting} />
      ) : (
        <div className="space-y-2">
          <fieldset className="flex flex-wrap gap-x-4 gap-y-1" data-testid="matrix-picker">
            <legend className="text-xs text-gray-400">Roles to compare</legend>
            {rows.map(r => (
              <label key={r.id} className="flex items-center gap-1.5 text-xs text-gray-300">
                <input type="checkbox" checked={columnIds.includes(r.id)} data-testid={`pick-${r.id}`}
                  onChange={e => setPickColumns(toggleIn(columnIds, r.id, e.target.checked))} />{r.name}
              </label>
            ))}
          </fieldset>
          <RoleMatrix model={matrixModel(schema, matrixRows, columnIds)} onToggle={onMatrixToggle} />
        </div>
      )}
      {historyOf ? <HistoryPanel role={historyOf.role} versions={historyOf.versions} loading={historyOf.loading} error={historyOf.error} onRevert={setReverting} onClose={() => setHistoryOf(null)} /> : null}
      <div className="space-y-1">
        <h3 className="text-sm font-bold text-gray-200">Assignments</h3>
        <AssignmentsTable rows={assigned} onRemove={setRemoving} />
      </div>
      {assign !== null ? (
        <AssignDialog roles={assignableCustom(data.roles)} builtin={data.builtin} principals={lookups?.principals} lookups={lk} initialRole={assign}
          onAssign={body => customRolesApi.assign(body)} onClose={ok => { setAssign(null); if (ok) { setNotice('Role assigned.'); refresh() } }} />
      ) : null}
      {removing ? (
        <ConfirmDialog title="Remove this assignment?" danger confirmLabel="Remove" body={`${removing.who} will no longer hold ${removing.role} (${removing.where}).`}
          onConfirm={() => customRolesApi.unassign(removing.id)} onClose={out => { setRemoving(null); if (out) { setNotice('Assignment removed.'); refresh() } }} />
      ) : null}
      {deleting ? (
        <ConfirmDialog title={`Delete ${deleting.name}?`} danger confirmLabel="Delete" body="The role is not assigned to anyone. This cannot be undone."
          onConfirm={() => customRolesApi.remove(deleting.id).catch(e => { throw new Error(failure(e)) })}
          onClose={out => { setDeleting(null); if (out) { setNotice('Role deleted.'); refresh() } }} />
      ) : null}
      {reverting ? (
        <ConfirmDialog title={`Revert to version ${reverting.version}?`} confirmLabel="Revert"
          body={`The role's permissions and settings go back to version ${reverting.version}, saved as a new version. People who hold the role are affected at once.`}
          onConfirm={() => customRolesApi.revert(historyOf.role.id, reverting.version, historyOf.role.version).catch(e => { throw new Error(failure(e)) })}
          onClose={out => { setReverting(null); if (out) { setNotice('Reverted as a new version.'); setHistoryOf(null); refresh() } }} />
      ) : null}
    </section>
  )
}
