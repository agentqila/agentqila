import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import CreateDialog from '../../components/ds/CreateDialog'
import DialogLayer from '../../components/ds/DialogLayer'
import Alert from '../../components/ds/Alert'
import { Pill } from '../../components/ds/Wf'
import { useStore } from '../../store'
import useLoad from '../../components/ds/useLoad'
import { accessApi, historyApi, usersApi, r1Api } from '../../workspaceApi'
import { credentialRows, errorText, roleChoices } from '../../ds/accessView'
import { startPreview } from '../../ds/roleViewSession'
import {
  KIND_OPTIONS, LIST_CAP, NEW_PASSWORD_WARNING, STATUS_OPTIONS, accessLine, accessRows, ago, historyLines, instanceKeyLines, newUserError,
  optionsOf, personOf, reachCell, reachText, sourceLabel, stripChips, userRows,
} from '../../ds/usersView'
import { PageHeader } from './common'
import LevelChip, { useScopedLevels } from '../../components/ds/LevelChip'
import ScopeFilters, { ScopeChips, useScopeFilter } from '../../components/ds/ScopeFilters'
import { levelOfRow, levelSortText } from '../../ds/levelChip'
import { keepMatches, scopeSortText } from '../../ds/scopeFilter'
import { AccessDetail, CredentialsTable, ManagedPill } from './AccessParts'
import { AccessHistorySection, ExportAccessButton } from './AccessHistory'
import { ActiveCell, PasswordShown, ResetCell, ResetDialogs, RoleCell, SMALL_BTN } from './UserControls'

const BTN = 'px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-200 text-xs font-mono hover:bg-cyan-500/25 disabled:opacity-40'
const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'
const LAZY_MAX = 40
const TONE = { warn: 'bg-amber-500/10 border-amber-500/30 text-amber-200' }
const LEVEL_TONE = { manage: 'ok', content: 'info', read: 'plain', browse: 'plain' }

/** The summary strip: one chip per number an admin asks first. */
export function UsersStrip({ summary, truncated }) {
  const chips = stripChips(summary, truncated)
  if (!chips.length) return null
  return (
    <ul className="flex flex-wrap items-center gap-1.5 list-none p-0 m-0" data-testid="users-strip" aria-label="Summary">
      {chips.map(c => (
        <li key={c.key} data-testid={`chip-${c.key}`} title={c.title || undefined}
          className={`px-2 py-0.5 rounded-full border cc-text-meta ${TONE[c.tone] || 'bg-white/5 border-white/10 text-gray-300'}`}>{c.text}</li>
      ))}
    </ul>
  )
}

function Initial({ name }) {
  return (
    <span className="shrink-0 w-10 h-10 rounded-lg bg-cyan-500/10 border border-cyan-500/20 text-cyan-300 flex items-center justify-center text-base font-bold uppercase" aria-hidden="true">
      {String(name || '?').trim()[0] || '?'}
    </span>
  )
}

function Fact({ label, children, testid }) {
  return (
    <div className="grid grid-cols-[9rem_1fr] gap-3 py-1.5 border-t border-white/5 first:border-t-0 items-center" data-testid={testid}>
      <dt className="text-gray-500">{label}</dt>
      <dd className="text-gray-200 min-w-0 break-words">{children}</dd>
    </div>
  )
}

function Section({ title, children, note, testid }) {
  return (
    <section className="space-y-1.5" data-testid={testid}>
      <h3 className="text-sm font-bold text-gray-200">{title}</h3>
      {note ? <p className="text-gray-500">{note}</p> : null}
      {children}
    </section>
  )
}

/** The local access answer: the level on every node, why, and the credentials. */
export function LocalAccess({ access, now }) {
  const [all, setAll] = useState(false)
  const rows = accessRows(access.nodes)
  const shown = all ? [...rows.reached, ...(access.nodes || []).filter(n => n.level === 'none')] : rows.reached
  const creds = credentialRows(access.credentials, now)
  const keys = instanceKeyLines(access.instance)
  return (
    <div className="space-y-5 text-xs" data-testid="access-detail">
      <Section title="Organization role" testid="access-org-role">
        <p className="text-gray-300"><span className="font-mono text-cyan-200">{access.org_role.role || 'none'}</span>
          <span className="text-gray-500"> · {access.org_role.source} · {access.status}</span></p>
        <p className="text-gray-500">In local mode the role is the access: every grant is capped by it, and an admin reaches every node.</p>
      </Section>
      <Section title="What they can reach" testid="access-nodes" note={accessLine(rows)}>
        {shown.length === 0 ? null : (
          <table className="w-full">
            <thead><tr><th className={TH}>Node</th><th className={TH}>Level</th><th className={TH}>Why</th></tr></thead>
            <tbody>
              {shown.map(n => (
                <tr key={n.id} className={`border-t border-white/5 ${n.level === 'none' ? 'opacity-60' : ''}`}>
                  <td className={TD}><span className="text-gray-200">{n.name}</span> <span className="text-gray-600">{n.kind}</span></td>
                  <td className={TD}><Pill tone={LEVEL_TONE[n.level] || 'plain'}>{n.level}</Pill>{n.capped ? <span className="ml-1 text-amber-300">capped</span> : null}</td>
                  <td className={`${TD} text-gray-400`}>{n.source || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {rows.unreached ? (
          <button type="button" className="cc-text-meta font-mono text-cyan-300 hover:underline" onClick={() => setAll(v => !v)} data-testid="access-toggle">
            {all ? 'Hide nodes out of reach' : `Show ${rows.unreached} ${rows.unreached === 1 ? 'node' : 'nodes'} out of reach`}</button>
        ) : null}
      </Section>
      <Section title="Credentials" testid="access-credentials" note="Keys, tokens and sign-ins this account holds. Secrets are never shown.">
        <CredentialsTable creds={creds} />
        {keys.map(k => <p key={k} className="text-gray-500" data-testid="instance-key">{k}.</p>)}
      </Section>
    </div>
  )
}

/** Audit rows about the account (or by it), as sentences. */
export function LocalHistory({ data }) {
  const lines = historyLines(data.rows)
  if (!lines.length) return <p className="text-xs text-gray-500" data-testid="history-empty">No recorded changes in the last {data.window_days} days.</p>
  return (
    <div className="text-xs">
      <table className="w-full" data-testid="history-table">
        <thead><tr><th className={TH}>When</th><th className={TH}>Who</th><th className={TH}>What</th></tr></thead>
        <tbody>
          {lines.map(l => (
            <tr key={l.id} className="border-t border-white/5">
              <td className={`${TD} text-gray-400 whitespace-nowrap`}>{l.when}</td>
              <td className={`${TD} font-mono text-gray-300`}>{l.actor}</td>
              <td className={`${TD} text-gray-200`}>{l.text}{l.direction === 'by' ? <span className="text-gray-600"> · done by this account</span> : null}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {data.truncated ? <p className="cc-text-meta text-gray-500 mt-1">Older changes exist; only the newest are shown.</p> : null}
    </div>
  )
}

function Overview({ row, people, roles, busy, viewerIsAdmin, onRole, onActive, onReset, reach }) {
  const p = personOf(row)
  const editable = row.kind === 'person'
  return (
    <div className="space-y-4 text-xs" data-testid="drawer-overview">
      <dl className="rounded-lg border border-white/5 px-3">
        <Fact label="Username"><span className="font-mono">{row.id}</span></Fact>
        <Fact label="Kind">{row.kindLabel}</Fact>
        <Fact label="Role" testid="fact-role">{editable
          ? <RoleCell person={p} people={people} roles={roles} busy={busy} onRole={onRole} />
          : <span className="text-gray-500">No organization role</span>}</Fact>
        <Fact label="Source">{row.sourceLabel}{row.managed ? <> <ManagedPill /></> : null}</Fact>
        <Fact label="Status"><StatusBadge status={row.status} /></Fact>
        <Fact label="Last sign-in" testid="fact-last">{row.kind !== 'person' ? '—' : row.last_sign_in ? `${ago(row.last_sign_in)} · ${row.last_sign_in.slice(0, 16).replace('T', ' ')}` : 'Never'}</Fact>
        <Fact label="Two-step sign-in (MFA)" testid="fact-mfa">{row.mfaText}</Fact>
        <Fact label="Credentials">{row.credentials} {row.credentials === 1 ? 'key or token' : 'keys and tokens'}</Fact>
        <Fact label="Reaches">{reachText(row, reach)}</Fact>
        <Fact label="Created">{row.created_at ? row.created_at.slice(0, 10) : '—'}</Fact>
      </dl>
      {editable ? (
        <div className="flex flex-wrap items-center gap-2" data-testid="drawer-actions">
          <ActiveCell person={p} people={people} busy={busy} onActive={onActive} />
          <ResetCell person={p} viewerIsAdmin={viewerIsAdmin} busy={busy} onReset={onReset} />
          {!row.local ? <span className="text-gray-500">This person comes from the identity provider; change them there.</span> : null}
        </div>
      ) : <p className="text-gray-500">Service accounts and agents are not edited here; their keys are listed on the Access tab.</p>}
    </div>
  )
}

const TABS = [['overview', 'Overview'], ['access', 'Access'], ['history', 'History']]

function Drawer({ row, shared, reach, people, roles, defs, busy, viewerIsAdmin, onClose, onRole, onActive, onReset, onReach }) {
  const [tab, setTab] = useState('overview')
  const navigate = useNavigate()
  const roleView = useStore(s => s.roleView)   // role-based views: "see as this user" (a read-only preview of their organization role)
  const canPreview = !!roleView && row.kind === 'person' && !!row.role && ((roleView.capabilities || []).includes('roles.manage') || roleView.org_role === 'admin')
  const canAccess = shared || row.local
  const wantAccess = tab === 'access' && canAccess
  const [{ data: access, loading: aLoading, error: aError }] = useLoad(
    () => (wantAccess ? (shared ? accessApi.userAccess(row.id) : usersApi.access(row.id)) : Promise.resolve(null)), [row.id, wantAccess])
  const wantHistory = tab === 'history' && !shared
  const [{ data: history, loading: hLoading, error: hError }] = useLoad(
    () => (wantHistory ? usersApi.history(row.id) : Promise.resolve(null)), [row.id, wantHistory])
  useEffect(() => {
    if (!access || row.kind !== 'person') return
    const n = shared ? (access.nodes || []).filter(x => x.kind === 'namespace').length : access.reaches
    if (Number.isFinite(n)) onReach(row.id, n)
  }, [access])  // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <DialogLayer onClose={onClose}>
      <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-modal="true" aria-label={`${row.name} user details`} data-testid="user-drawer">
        <div className="absolute inset-0 bg-black/50" onClick={onClose} />
        <aside data-dialog-panel data-autofocus tabIndex={-1} className="outline-none relative w-full max-w-xl h-full overflow-y-auto bg-[#0d1117] border-l border-white/15 shadow-2xl">
          <div className="p-4 pb-0 space-y-3 border-b border-white/10">
            <div className="flex items-start gap-3">
              <Initial name={row.name} />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-lg font-bold text-white truncate">{row.name}</h2>
                  <Pill>{row.kindLabel}</Pill>
                  {row.role ? <Pill tone="info">{row.role}</Pill> : null}
                  <Pill tone={row.status === 'active' ? 'ok' : 'warn'}>{row.status}</Pill>
                </div>
                <div className="mt-0.5 cc-text-meta font-mono text-gray-600">{row.id} · {sourceLabel(row.source)}</div>
                {canPreview ? (
                  <button type="button" className="mt-1 px-2 py-0.5 rounded bg-white/5 border border-white/15 cc-text-meta font-mono text-gray-300 hover:bg-white/10" data-testid="user-preview"
                    title="See the dashboard as this person's organization role sees it (read-only)"
                    onClick={() => { if (startPreview(row.role, `${row.name} (${row.role})`)) { onClose(); navigate('/') } }}>Preview as role</button>
                ) : null}
              </div>
              <button type="button" onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-200 p-1">&#10005;</button>
            </div>
            <div role="tablist" aria-label="User sections" className="flex gap-1 overflow-x-auto">
              {TABS.map(([id, label]) => (
                <button key={id} role="tab" type="button" aria-selected={tab === id} data-testid={`drawer-tab-${id}`} onClick={() => setTab(id)}
                  className={`px-3 py-2 text-xs font-mono -mb-px whitespace-nowrap ${tab === id ? 'text-cyan-400 border-b-2 border-cyan-400' : 'text-gray-500 hover:text-gray-300'}`}>{label}</button>
              ))}
            </div>
          </div>
          <div className="p-4">
            {tab === 'overview' ? <Overview row={row} people={people} roles={roles} busy={busy} viewerIsAdmin={viewerIsAdmin}
              onRole={onRole} onActive={onActive} onReset={onReset} reach={reach} /> : null}
            {tab === 'access' ? (
              <div data-testid="drawer-access">
                {!canAccess ? <p className="text-xs text-gray-500">Access is shown for people with a local account. A service account reaches what its workspaces and keys allow.</p> : null}
                {aError ? <Alert>{aError}</Alert> : null}
                {aLoading && !access ? <p className="text-xs text-gray-500" role="status">Loading…</p> : null}
                {access && shared ? <AccessDetail access={access} defs={defs} now={Date.now()} /> : null}
                {access && !shared ? <LocalAccess access={access} now={Date.now()} /> : null}
              </div>
            ) : null}
            {tab === 'history' ? (
              <div data-testid="drawer-history" className="space-y-1.5">
                <h3 className="text-sm font-bold text-gray-200">Recent changes</h3>
                {shared ? <AccessHistorySection principal={row.id} /> : (
                  <>
                    {hError ? <Alert>{hError}</Alert> : null}
                    {hLoading && !history ? <p className="text-xs text-gray-500" role="status">Loading…</p> : null}
                    {history ? <LocalHistory data={history} /> : null}
                  </>
                )}
              </div>
            ) : null}
          </div>
        </aside>
      </div>
    </DialogLayer>
  )
}

/** The Users page, the same in local and shared mode: list + summary, search and filters, a drawer per row, New user. */
export default function UsersConsole() {
  const ctx = useStore(s => s.catalogContext)
  const shared = !!ctx && ctx.mode === 'shared'
  const viewerIsAdmin = useStore(s => s.user?.role) === 'admin'
  const [{ data, loading, error }, reload] = useLoad(() => usersApi.list(), [])
  const [{ data: matrix }] = useLoad(() => (shared ? accessApi.roles().catch(() => null) : Promise.resolve(null)), [shared])
  const roles = useMemo(() => roleChoices(matrix), [matrix])
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [failure, setFailure] = useState('')
  const [openId, setOpenId] = useState(null)
  const [resetting, setResetting] = useState(null)
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState(null)
  const [lazy, setLazy] = useState({})
  const rows = useMemo(() => userRows(data ? data.users : []), [data])
  const people = useMemo(() => rows.map(personOf), [rows])
  const open = rows.find(r => r.id === openId) || null

  // Shared mode: the reach of the first people comes from the access answer, a few at a time; a person beyond that is a dash.
  useEffect(() => {
    if (!shared || !rows.length) return undefined
    let live = true
    const todo = rows.filter(r => r.kind === 'person' && r.reaches === null)
    const first = todo.slice(0, LAZY_MAX)
    setLazy(l => ({ ...Object.fromEntries(todo.slice(LAZY_MAX).map(r => [r.id, null])), ...l }))
    ;(async () => {
      for (let i = 0; i < first.length && live; i += 4) {
        await Promise.all(first.slice(i, i + 4).map(r => accessApi.userAccess(r.id)
          .then(a => (live ? setLazy(l => ({ ...l, [r.id]: (a.nodes || []).filter(n => n.kind === 'namespace').length })) : null))
          .catch(() => (live ? setLazy(l => ({ ...l, [r.id]: null })) : null))))
      }
    })()
    return () => { live = false }
  }, [shared, rows])  // eslint-disable-line react-hooks/exhaustive-deps

  const change = async (person, body, done) => {
    setBusy(true); setFailure(''); setMessage('')
    try {
      await r1Api.updateUser(person.id, body)
      setMessage(done)
    } catch (e) {
      setFailure(errorText(e))  // the server's refusal (e.g. the last active admin) is the message
    } finally {
      setBusy(false)
      reload()
    }
  }
  const onRole = (p, role) => change(p, { role }, `${p.id} is now ${role}`)
  const onActive = (p, active) => change(p, { active }, `${p.id} ${active ? 'reactivated' : 'deactivated'}`)

  const columns = [
    { key: 'name', label: 'User', sortable: true, render: u => (
      <span className="block min-w-0"><span className="text-gray-200">{u.name}</span>
        {u.name !== u.id ? <span className="block font-mono cc-text-meta text-gray-600">{u.id}</span> : null}
        {u.local && u.kind === 'person' ? <Link className="block cc-text-meta font-mono text-cyan-300 hover:underline" to={`/profile/${encodeURIComponent(u.id)}`} data-testid={`user-profile-${u.id}`}>Profile</Link> : null}</span>) },
    { key: 'kindLabel', label: 'Kind', sortable: true },
    { key: 'role', label: 'Role', sortable: true, render: u => (u.role ? <span className="font-mono text-gray-300">{u.role}</span> : <span className="text-gray-600">—</span>) },
    { key: 'levelText', label: 'Level', sortable: true, render: u => { const l = levelOfRow(levels, 'users', u.id); return l ? <LevelChip level={l.key} detail={l.detail} /> : <span className="text-gray-600">—</span> } },
    { key: 'workspaceText', label: 'Workspace', sortable: true, render: u => <ScopeChips levels={levels} kind="users" id={u.id} dimension="workspace" /> },
    { key: 'departmentText', label: 'Department', sortable: true, render: u => <ScopeChips levels={levels} kind="users" id={u.id} dimension="department" /> },
    { key: 'sourceLabel', label: 'Source', sortable: true },
    { key: 'status', label: 'Status', sortable: true, render: u => <StatusBadge status={u.status} /> },
    { key: 'last_sign_in', label: 'Last sign-in', sortable: true, render: u => <span title={u.last_sign_in || undefined} className={`whitespace-nowrap ${u.last_sign_in ? '' : 'text-gray-500'}`}>{u.lastText}</span> },
    { key: 'mfaText', label: 'MFA', sortable: true, render: u => <span className={u.mfa === false && u.status === 'active' ? 'text-amber-300' : u.mfa ? 'text-emerald-300' : 'text-gray-600'}>{u.mfaText}</span> },
    { key: 'credentials', label: 'Keys', sortable: true, render: u => <span className="tabular-nums">{u.credentials}</span> },
    { key: 'reachN', label: 'Namespaces', sortable: true, render: u => <span className="text-gray-300 tabular-nums" title="Namespaces this account reaches">{reachCell(u, lazy)}</span> },
  ]
  // the Level, Workspace and Department columns and the filters: the server's answer (Rust), the filter ids in the URL
  const { filter, set: setScope } = useScopeFilter()
  const { levels, loading: levelsLoading, error: levelsError, settling } = useScopedLevels(filter)
  const tableRows = useMemo(() => keepMatches(rows, levels).map(r => ({ ...r, levelText: levelSortText(levels, 'users', r.id), workspaceText: scopeSortText(levels, 'users', r.id, 'workspace'), departmentText: scopeSortText(levels, 'users', r.id, 'department'), reachN: r.reaches !== null ? r.reaches : (Number.isFinite(lazy[r.id]) ? lazy[r.id] : null) })), [rows, lazy, levels])
  const filters = [
    { key: 'kind', label: 'Kind', options: KIND_OPTIONS.map(([value, label]) => ({ value, label })) },
    { key: 'role', label: 'Role', options: optionsOf(rows, 'role') },
    { key: 'status', label: 'Status', options: STATUS_OPTIONS.map(([value, label]) => ({ value, label })) },
    { key: 'source', label: 'Source', options: optionsOf(rows, 'source', sourceLabel) },
    { key: 'mfaText', label: 'MFA', options: [{ value: 'Off', label: 'Off' }, { value: 'On', label: 'On' }] },  // the Control tower's access hygiene links here
    { key: 'signedIn', label: 'Sign-in', options: [{ value: 'never', label: 'Never signed in' }, { value: 'yes', label: 'Has signed in' }] },
  ]
  const fields = [
    { name: 'username', label: 'Username', type: 'text', required: true, placeholder: 'ann.lee', validate: (v, vals) => newUserError(v, vals.role, roles) || null,
      help: 'A local account that signs in with a password.' },
    { name: 'role', label: 'Role', type: 'select', required: true, default: 'viewer', options: roles,
      help: 'What the account may do. You can change it later.' },
  ]
  return (
    <div className="space-y-3" data-testid="account-users">
      <PageHeader title="Users">
        <span className="flex items-center gap-3">
          {shared ? <ExportAccessButton /> : null}
          {shared ? <Link className="text-xs font-mono text-cyan-300" to="/account/roles" data-testid="roles-link">What each role can do →</Link> : null}
          {viewerIsAdmin ? <button type="button" className={BTN} onClick={() => setCreating(true)} data-testid="new-user">New user</button> : null}
        </span>
      </PageHeader>
      <p className="text-xs text-gray-500">Everyone who can sign in or call this install, in one list: people, service accounts and agents. Open a row to see what they reach, why, and what changed.</p>
      {data ? <UsersStrip summary={data.summary} truncated={data.truncated} /> : null}
      {failure ? <Alert testid="users-failure">{failure}</Alert> : null}
      {message ? <p className="text-xs text-emerald-300" role="status" data-testid="users-status">{message}</p> : null}
      <ScopeFilters levels={levels} loading={levelsLoading} error={levelsError} filter={filter} onChange={setScope} />
      <DataTable columns={columns} rows={tableRows} loading={loading || settling} error={error} testid="users"
        search={{ placeholder: 'Search name, id or role…', fields: ['name', 'id', 'role'] }} filters={filters}
        onRowClick={r => setOpenId(r.id)} defaultSort={{ key: 'name', dir: 'asc' }} empty={filter.workspaces.length || filter.departments.length ? undefined : { title: 'No users' }} />
      {data && data.truncated ? <p className="text-xs text-amber-300" data-testid="users-truncated">Showing the first {LIST_CAP} accounts. Search narrows what is loaded here, not the rest; use the Access export to see everyone.</p> : null}
      {resetting && <ResetDialogs person={resetting} onClose={done => { if (done) setMessage(`Password reset for ${resetting.id}`); setResetting(null) }} />}
      {creating && (
        <CreateDialog title="New user" fields={fields} submitLabel="Create user"
          note="A one-time password is generated and shown once."
          onSubmit={v => usersApi.create(v.username.trim(), v.role)}
          onClose={out => { setCreating(false); if (out && out.password) { setCreated(out); reload() } }} />
      )}
      {created && <PasswordShown title={`Password for ${created.username}`} password={created.password} warning={NEW_PASSWORD_WARNING}
        testid="new-user-password-shown" onDone={() => { setMessage(`Created ${created.username} as ${created.role}`); setCreated(null) }} />}
      {open && <Drawer row={open} shared={shared} reach={lazy} people={people} roles={roles} defs={matrix ? matrix.actions : []} busy={busy} viewerIsAdmin={viewerIsAdmin}
        onClose={() => setOpenId(null)} onRole={onRole} onActive={onActive} onReset={setResetting}
        onReach={(id, n) => setLazy(l => (l[id] === n ? l : { ...l, [id]: n }))} />}
    </div>
  )
}
