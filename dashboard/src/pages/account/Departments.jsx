import React, { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { accountApi } from '../../workspaceApi'
import useLoad from '../../components/ds/useLoad'
import { AccountGate, LocalInstallBanner, PageHeader, principalOptions } from './common'
import { useStore } from '../../store'
import { wsPath } from '../../shell'
import DepartmentPolicy from '../../components/ds/DepartmentPolicy'
import DelegationsPanel from '../../components/ds/DelegationsPanel'
import Modal from '../../components/ds/Modal'
import useMyScopes from '../../components/ds/useMyScopes'
import { delegationApi } from '../../workspaceApi'
import { hasDelegation, departmentTabs, pickDepartmentTab, departmentMonitorLinks, roleOptionsFor } from '../../ds/delegationsView'
import { DEPARTMENTS_INTRO, NAME_MAX, nameProblem, lengthHint, departmentRows, onlyDefault, movableWorkspaces, workspacesIn, lifecycleState, count } from '../../ds/departmentsView'
import { useSearchParams } from 'react-router-dom'
import { ViewAsButton } from '../../components/ds/ViewAs'
import LevelChip from '../../components/ds/LevelChip'
import SampleOrgCard, { SampleBadge } from '../../components/ds/SampleOrg'

const input = 'bg-gray-900 text-gray-200 rounded border border-white/20 p-2 text-sm min-w-0 max-w-full'
const button = 'rounded border border-cyan-400/40 px-3 py-2 text-sm text-cyan-300 disabled:opacity-40'
const dangerButton = 'rounded border border-red-400/40 px-3 py-2 text-sm text-red-300 disabled:opacity-40'
const pendingKey = 'cc_pending_workspace_setup'
function pendingSetup() {
  try { return JSON.parse(sessionStorage.getItem(pendingKey) || 'null') } catch { return null }
}

function Badge({ children, tone = 'gray' }) {
  const color = tone === 'cyan' ? 'border-cyan-400/40 text-cyan-300' : 'border-white/20 text-gray-400'
  return <span className={`rounded border px-1.5 py-0.5 text-xs uppercase tracking-wide shrink-0 ${color}`}>{children}</span>
}

// The "+ New department" dialog: a name (required), an optional first administrator and an optional first workspace.
// Everything is done by the existing routes in order; the result is shown before the dialog closes.
export function NewDepartmentDialog({ departments, onClose, onDone }) {
  const [people] = useLoad(() => accountApi.principals({ kind: 'user' }), [])
  const [name, setName] = useState('')
  const [touched, setTouched] = useState(false)
  const [admin, setAdmin] = useState('')
  const [withWorkspace, setWithWorkspace] = useState(false)
  const [workspaceName, setWorkspaceName] = useState('')
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const [result, setResult] = useState(null)
  const problem = nameProblem(name, departments)
  const workspaceProblem = withWorkspace && !workspaceName.trim() ? 'Give the first workspace a name.' : ''
  const users = principalOptions(people.data, ['user'])
  const submit = async event => {
    event.preventDefault(); setTouched(true)
    if (problem || workspaceProblem) return
    setBusy(true); setFailure('')
    const done = []; const notes = []
    let created = null
    try {
      created = await accountApi.createDepartment({ name: name.trim() })
      done.push(`Department "${name.trim()}" created.`)
      if (admin) {
        try {
          const info = await delegationApi.department(created.id)
          const roles = roleOptionsFor(info?.role_options, 'department')
          const role = (roles.find(r => r.value === 'department_admin') || roles[0])?.value
          if (!role) throw new Error('no_department_role')
          await delegationApi.grant(`/api/account/departments/${encodeURIComponent(created.id)}/delegations`, { principal_id: admin, role, scope_kind: 'department', scope_id: created.id })
          done.push(`${users.find(u => u.value === admin)?.label || admin} appointed as administrator.`)
        } catch (e) { notes.push(`The administrator could not be appointed (${e.message}). Add them from the Administrators section.`) }
      }
      let workspace = null
      if (withWorkspace) {
        try {
          const out = await accountApi.setupWorkspace({ name: workspaceName.trim(), department_id: created.id, request_id: crypto.randomUUID() })
          workspace = out.workspace_id
          done.push(`Workspace "${workspaceName.trim()}" created.`)
        } catch (e) { notes.push(`The workspace could not be created (${e.message}). Create it from the Workspaces section.`) }
      }
      setResult({ id: created.id, done, notes, workspace })
    } catch (e) { setFailure(created ? e.message : `The department was not created (${e.message}).`) } finally { setBusy(false) }
  }
  if (result) {
    return <Modal title="Department ready" onClose={() => onDone(result.id)} testid="new-department-result">
      <div className="p-5 space-y-3 text-sm">
        <ul className="space-y-1 list-disc pl-5">{result.done.map(t => <li key={t}>{t}</li>)}</ul>
        {result.notes.map(t => <p key={t} role="alert" className="text-amber-300">{t}</p>)}
        <div className="flex flex-wrap gap-2 justify-end">
          {result.workspace ? <Link className={button} to={wsPath(result.workspace, '/connect/applications')}>Connect an application</Link> : null}
          <button className={button} autoFocus onClick={() => onDone(result.id)}>Open the department</button>
        </div>
      </div>
    </Modal>
  }
  return <Modal title="New department" onClose={onClose} testid="new-department-dialog" description="A department groups workspaces. You can add administrators and workspaces later.">
    <form className="p-5 space-y-4 text-sm" onSubmit={submit} noValidate>
      <div className="space-y-1">
        <label htmlFor="new-department-name" className="block font-medium">Name <span className="text-red-300" aria-hidden="true">*</span></label>
        <input id="new-department-name" aria-label="New department name" required maxLength={NAME_MAX} className={`${input} w-full`} value={name}
          onChange={event => setName(event.target.value)} onBlur={() => setTouched(true)} placeholder="Finance" aria-invalid={touched && !!problem}
          aria-describedby="new-department-name-help" autoFocus />
        <p id="new-department-name-help" className="flex justify-between gap-3 text-xs text-gray-400"><span>Usually a team or function, such as Finance or Engineering.</span><span>{lengthHint(name)}</span></p>
        {touched && problem ? <p role="alert" className="text-xs text-red-300">{problem}</p> : null}
      </div>
      <div className="space-y-1">
        <label htmlFor="new-department-admin" className="block font-medium">First administrator <span className="text-gray-400 font-normal">(optional)</span></label>
        <select id="new-department-admin" className={`${input} w-full`} value={admin} onChange={event => setAdmin(event.target.value)}>
          <option value="">No one yet</option>
          {users.map(u => <option key={u.value} value={u.value}>{u.label}</option>)}
        </select>
        {people.error ? <p role="alert" className="text-xs text-amber-300" data-testid="people-load-error">Could not load the list of people ({String(people.error.message || people.error)}), so a first administrator cannot be picked now. You can appoint one after the department is created.</p> : null}
        <p className="text-xs text-gray-400">A department administrator appoints workspace admins and application owners inside the department.</p>
      </div>
      <div className="space-y-2">
        <label className="flex items-center gap-2"><input type="checkbox" checked={withWorkspace} onChange={event => setWithWorkspace(event.target.checked)} /> Create a first workspace now</label>
        {withWorkspace ? <div className="space-y-1">
          <input aria-label="First workspace name" maxLength={NAME_MAX} className={`${input} w-full`} value={workspaceName} onChange={event => setWorkspaceName(event.target.value)} placeholder="Accounts Payable" />
          {touched && workspaceProblem ? <p role="alert" className="text-xs text-red-300">{workspaceProblem}</p> : null}
          <p className="text-xs text-gray-400">It gets its own catalog and run storage, and you become its administrator.</p>
        </div> : null}
      </div>
      {failure ? <p role="alert" className="text-red-300">{failure}</p> : null}
      <div className="flex flex-wrap gap-2 justify-end">
        <button type="button" className="rounded border border-white/20 px-3 py-2 text-sm text-gray-300" onClick={onClose}>Cancel</button>
        <button className={button} disabled={busy}>Create department</button>
      </div>
    </form>
  </Modal>
}

function Section({ title, hint, children, testid, tone }) {
  return <section className={`glass-card p-4 space-y-3 ${tone === 'danger' ? 'border border-red-500/30' : ''}`} data-testid={testid}>
    <div><h2 className={`font-bold ${tone === 'danger' ? 'text-red-300' : ''}`}>{title}</h2>{hint ? <p className="text-xs text-gray-400">{hint}</p> : null}</div>
    {children}
  </section>
}

export function DepartmentDetail({ department, workspaces, departments, adminCount, active, busy, run, setNotice, refresh }) {
  const navigate = useNavigate()
  const inside = workspacesIn(workspaces, department.id)
  const movable = movableWorkspaces(workspaces, department.id)
  const life = lifecycleState(department, department.workspaces ?? inside.length)
  const [moveId, setMoveId] = useState('')
  const [previews, setPreviews] = useState({})
  const [workspaceName, setWorkspaceName] = useState(() => pendingSetup()?.payload?.name || '')
  const [attempt, setAttempt] = useState(pendingSetup)
  const [rename, setRename] = useState(department.name)
  const mover = movable.find(w => w.id === moveId)
  const preview = mover ? previews[mover.id] : null
  const previewed = !!mover && preview?.target?.department_id === department.id
  const renameProblem = nameProblem(rename, departments, department.id)
  return <div className="space-y-4" data-testid="department-detail">
    <Section title={department.name} testid="department-overview" hint="Overview">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        {department.is_default ? <Badge tone="cyan">default</Badge> : null}
        <LevelChip level="department" />
        {department.status !== 'active' ? <Badge>{department.status}</Badge> : null}
        <span>{count(department.workspaces ?? inside.length, 'workspace')}</span><span className="text-gray-500">·</span>
        <span>{adminCount === null || adminCount === undefined ? 'administrators: see below' : count(adminCount, 'administrator')}</span>
        <span className="ml-auto flex items-center gap-3"><Link to={`/account/organization?node=${encodeURIComponent(department.id)}`} className="text-cyan-300 hover:underline" data-testid="open-in-tree">Open in tree</Link> {department.status === 'active' ? <ViewAsButton target={{ kind: 'department', department: department.id }} label={`View as admin of ${department.name}`} /> : null}
        <Link className="text-cyan-300 underline" to={`/account/departments/${encodeURIComponent(department.id)}/monitor`} data-testid={`department-monitor-${department.id}`}>Monitor this department</Link></span>
      </div>
      {department.description ? <p className="text-sm text-gray-300">{department.description}</p> : null}
    </Section>

    <Section title="Workspaces in this department" hint="Moving a workspace changes who administers and budgets it. Existing access grants are unchanged." testid="department-workspaces">
      {inside.length ? <ul className="divide-y divide-white/10 text-sm">{inside.map(w => <li key={w.id} className="py-1.5 flex flex-wrap items-baseline gap-x-3">
        <Link className="text-cyan-300 underline" to={`/account/workspaces/${w.id}`}>{w.name}</Link> <LevelChip level="workspace" />
        {w.members !== undefined ? <span className="text-xs text-gray-400">{w.members} members</span> : null}</li>)}</ul>
        : <p className="text-sm text-gray-400">No workspaces here yet.</p>}
      <div className="space-y-2 border-t border-white/10 pt-3">
        <h3 className="text-sm font-medium">Move a workspace here</h3>
        {movable.length ? <div className="flex flex-wrap items-center gap-2">
          <select aria-label="Workspace to move here" className={input} value={moveId} onChange={event => setMoveId(event.target.value)}>
            <option value="">Choose a workspace</option>
            {movable.map(w => <option key={w.id} value={w.id}>{w.name} (now in {w.department_name || 'no department'})</option>)}
          </select>
          <button className={button} disabled={busy || !mover} onClick={() => run(async () => { const out = await accountApi.previewDepartment(mover.id, department.id); setPreviews(old => ({ ...old, [mover.id]: out })) })}>Preview policy changes</button>
          <button className={button} disabled={busy || !previewed} onClick={() => run(async () => {
            await accountApi.assignDepartment(mover.id, { department_id: department.id, expected_version: mover.department_version, expected_policy_version: preview.target.policy_version })
            setMoveId(''); setNotice('Ownership updated. Existing access grants are unchanged.')
          })}>Save ownership</button>
        </div> : <p className="text-sm text-gray-400">Every workspace is already in this department.</p>}
        {previewed ? <details open><summary className="text-cyan-300 text-sm">Effective settings before and after</summary><pre className="text-xs whitespace-pre-wrap overflow-x-auto">{JSON.stringify(preview.applications, null, 2)}</pre></details> : null}
      </div>
      {department.status === 'active' ? <form className="space-y-2 border-t border-white/10 pt-3" onSubmit={event => { event.preventDefault(); run(async () => {
        const payload = { name: workspaceName.trim(), department_id: department.id }
        const fingerprint = JSON.stringify(payload)
        const requestId = attempt?.fingerprint === fingerprint ? attempt.id : crypto.randomUUID()
        const pending = { fingerprint, id: requestId, payload }
        setAttempt(pending)
        try { sessionStorage.setItem(pendingKey, JSON.stringify(pending)) } catch { /* In-memory retries still work. */ }
        const out = await accountApi.setupWorkspace({ ...payload, request_id: requestId })
        try { sessionStorage.removeItem(pendingKey) } catch { /* No secrets are persisted. */ }
        refresh(); navigate(wsPath(out.workspace_id, '/connect/applications'))
      }) }}>
        <h3 className="text-sm font-medium">New workspace in this department</h3>
        <div className="flex flex-wrap gap-2">
          <input aria-label="Workspace name" required maxLength={NAME_MAX} className={input} value={workspaceName} onChange={event => setWorkspaceName(event.target.value)} placeholder="Workspace name" />
          <button className={button} disabled={busy}>Create and connect an application</button>
        </div>
        <p className="text-xs text-gray-400">It gets its own catalog and run storage, you become its workspace administrator, and you are granted read access to its runs. No credential is issued. <Link className="text-cyan-300 underline" to="/account/workspaces">Advanced workspace setup</Link></p>
      </form> : null}
    </Section>

    <Section title="Administrators" hint="Delegated administrators appoint workspace admins and application owners inside this department. Pick people from the list." testid="department-admins">
      <DelegationsPanel key={department.id} title={`Delegated administrators of ${department.name}`} testid={`delegations-${department.id}`} scopeKind="department" scopeId={department.id}
        list={() => delegationApi.department(department.id)} base={`/api/account/departments/${encodeURIComponent(department.id)}/delegations`} />
    </Section>

    <Section title="Evaluation governance" hint="Defaults every workspace in this department inherits." testid="department-governance">
      <DepartmentPolicy key={department.id} department={department.id} />
    </Section>

    <Section title="Danger zone" tone="danger" testid="department-danger">
      {life.rename ? <form className="space-y-1" onSubmit={event => { event.preventDefault(); if (!renameProblem && rename.trim() !== department.name) run(() => accountApi.updateDepartment(department.id, { expected_version: department.version, name: rename.trim() })) }}>
        <label className="block text-sm" htmlFor="rename-department">Rename</label>
        <div className="flex flex-wrap gap-2">
          <input id="rename-department" maxLength={NAME_MAX} className={input} value={rename} onChange={event => setRename(event.target.value)} />
          <button className={button} disabled={busy || !!renameProblem || rename.trim() === department.name}>Save name</button>
        </div>
        {renameProblem && rename.trim() !== department.name ? <p role="alert" className="text-xs text-red-300">{renameProblem}</p> : null}
      </form> : null}
      {!department.is_default ? <div className="space-y-1">
        <button className={dangerButton} disabled={busy || !life.archive} onClick={() => run(() => accountApi.updateDepartment(department.id, { expected_version: department.version, status: department.status === 'active' ? 'archived' : 'active' }))}>{department.status === 'active' ? 'Archive' : 'Restore'}</button>
        {life.why ? <p className="text-xs text-gray-400">{life.why}</p> : null}
      </div> : <p className="text-xs text-gray-400">{life.why}</p>}
    </Section>
  </div>
}

function DepartmentSetup() {
  const refresh = useStore(state => state.reloadWorkspaces)
  const [{ data, loading, error }, reload] = useLoad(async () => {
    const [departments, workspaces] = await Promise.all([accountApi.departments(), accountApi.workspaces()])
    const entries = await Promise.all(departments.map(d => delegationApi.department(d.id).then(r => [d.id, (r?.delegations || []).filter(x => !x.revoked_at).length]).catch(() => [d.id, null])))
    return { departments, workspaces, admins: Object.fromEntries(entries) }
  }, [])
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const [notice, setNotice] = useState('')
  const [query, setQuery] = useState('')
  const [picked, setPicked] = useState('')
  const [creating, setCreating] = useState(false)
  const run = async action => {
    setBusy(true); setFailure(''); setNotice('')
    try { await action(); reload() } catch (e) { setFailure(e.message) } finally { setBusy(false) }
  }
  const departments = data?.departments || []
  const active = departments.filter(d => d.status === 'active')
  const rows = departmentRows(departments, data?.admins, query)
  const current = departments.find(d => d.id === picked) || active.find(d => d.is_default) || departments[0]
  return <div className="space-y-5" data-testid="department-setup">
    <PageHeader title="Departments">
      <button className={button} onClick={() => setCreating(true)} data-testid="new-department">+ New department</button>
    </PageHeader>
    <LocalInstallBanner />
    <p className="text-sm text-gray-400" data-testid="departments-intro">{DEPARTMENTS_INTRO}</p>
    {loading ? <p>Loading departments...</p> : null}
    {error || failure ? <p role="alert" className="text-red-300">{failure || error}</p> : null}
    {notice ? <p role="status" className="text-cyan-300">{notice}</p> : null}
    {data && onlyDefault(departments) ? <div className="glass-card p-4 space-y-2" data-testid="departments-empty">
      <h2 className="font-bold">Everything is in the default department</h2>
      <p className="text-sm text-gray-400">Create a department such as Finance or Engineering to give a group of workspaces their own administrators, policy defaults and monitor.</p>
      <button className={button} onClick={() => setCreating(true)}>+ New department</button>
      <SampleOrgCard compact onChanged={() => { reload(); refresh() }} />
    </div> : null}
    {data ? <div className="grid gap-4 md:grid-cols-[18rem_minmax(0,1fr)] items-start">
      <nav aria-label="Departments" className="glass-card p-3 space-y-2" data-testid="department-list">
        <input type="search" aria-label="Search departments" className={`${input} w-full`} value={query} onChange={event => setQuery(event.target.value)} placeholder="Search departments" />
        <ul className="space-y-1">{rows.map(r => <li key={r.id}>
          <button type="button" aria-current={current?.id === r.id ? 'true' : undefined} data-testid={`department-row-${r.id}`} onClick={() => setPicked(r.id)}
            className={`w-full text-left rounded px-2 py-2 text-sm border ${current?.id === r.id ? 'border-cyan-400/50 bg-cyan-500/10' : 'border-transparent hover:bg-white/5'}`}>
            <span className="flex items-center gap-2 min-w-0"><span className="truncate font-medium">{r.name}</span>{r.isDefault ? <Badge tone="cyan">default</Badge> : null}<SampleBadge kind="departments" id={r.id} />{r.status !== 'active' ? <Badge>{r.status}</Badge> : null}</span>
            <span className="block text-xs text-gray-400">{count(r.workspaces, 'workspace')} · {r.admins === null ? '-' : count(r.admins, 'admin')}</span>
          </button></li>)}
          {!rows.length ? <li className="text-xs text-gray-400 px-2">No department matches.</li> : null}
        </ul>
      </nav>
      {current ? <DepartmentDetail key={current.id} department={current} workspaces={data.workspaces} departments={departments} adminCount={data.admins[current.id]}
        active={active} busy={busy} run={run} setNotice={setNotice} refresh={refresh} /> : null}
    </div> : null}
    {creating ? <NewDepartmentDialog departments={departments} onClose={() => setCreating(false)} onDone={id => { setCreating(false); setPicked(id); setQuery(''); reload(); refresh() }} /> : null}
  </div>
}

// A department admin who is not an org admin: only their own departments' delegated administrators (the server lists
// and decides; another department is never asked for).
function DelegatedDepartments({ scopes }) {
  const [params, setParams] = useSearchParams()
  const tabs = departmentTabs(scopes)
  const tab = pickDepartmentTab(tabs, params.get('tab'))
  const tabBar = <div role="tablist" className="flex gap-2" data-testid="departments-tabs">{tabs.map(t => <button key={t.id} role="tab" aria-selected={tab === t.id}
    className={`px-3 py-1 rounded text-sm ${tab === t.id ? 'bg-cyan-700 text-white' : 'text-gray-300'}`}
    onClick={() => { const p = new URLSearchParams(params); p.set('tab', t.id); setParams(p, { replace: true }) }}>{t.label}</button>)}</div>
  if (tab === 'monitor') {
    return <div className="space-y-4" data-testid="delegated-departments">
      <PageHeader title="My departments" />
      {tabBar}
      <ul className="space-y-2" data-testid="department-monitor-links">{departmentMonitorLinks(scopes).map(l => <li key={l.to}>
        <Link className="text-cyan-300 underline" to={l.to}>{l.label}</Link></li>)}</ul>
      <p className="text-xs text-gray-400">Each monitor rolls up only that department's workspaces.</p>
    </div>
  }
  return <div className="space-y-4" data-testid="delegated-departments">
    <PageHeader title="My departments" />
    {tabBar}
    <p className="text-sm text-gray-400">You administer these departments. You can appoint workspace admins and application owners inside them; department admins and auditors are appointed by an org admin.</p>
    {(scopes.departments || []).map(d => <DelegationsPanel key={d.id} title={`Delegated administrators of ${d.name}`} testid={`delegations-${d.id}`}
      scopeKind="department" scopeId={d.id} list={() => delegationApi.department(d.id)}
      base={`/api/account/departments/${encodeURIComponent(d.id)}/delegations`} />)}
  </div>
}

export default function Departments() {
  const user = useStore(state => state.user)
  const scopes = useMyScopes(user?.role !== 'admin')
  if (user?.role !== 'admin' && hasDelegation(scopes) && (scopes.departments || []).length) return <DelegatedDepartments scopes={scopes} />
  return <AccountGate><DepartmentSetup /></AccountGate>
}
