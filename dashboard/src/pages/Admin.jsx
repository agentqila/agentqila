import { useEffect, useState } from 'react'
import { askConfirm } from '../components/ds/askConfirm'
import { errorWords } from '../ds/errorWords'
import { apiFetch, isScopeChange, unlessScopeChanged } from '../api'
import { useStore } from '../store'
import { accountApi } from '../workspaceApi'
import { NoCell } from '../components/ds/Wf'
import InfoTip from '../components/ds/InfoTip'
import useTableFilter from '../components/ds/TableFilter'
import LoadNotes, { useFailNotes } from '../components/ds/LoadNotes'
import { SIGN_IN_NOTE, signInRows } from '../ds/signInAudit'
import { ASSET_KINDS, GRANTS_INTRO, GRANTS_RULES, PLANNED_VERBS, PRIVILEGES, WHO_KINDS, canGrant, formScope, grantRow } from '../ds/grantsView'
import { BUDGET_NOTE, budgetCaption, budgetRow, describeEffective, usd } from '../ds/adminView'
import Alert from '../components/ds/Alert'
import { NamespaceConsole } from './NamespaceConsole'
import UsersConsole from './account/UsersConsole'
import { ConsoleGroups } from './account/ConsoleHome'
import { adminSections } from '../ds/navLayout'

// Admin area (skeleton): users and roles, namespaces, grants with an effective-permission check, budgets (shown,
// not enforced: enforcement is a later release), and the audit log. Every call goes to routes the server already
// restricts to admins (ROUTE_PERMISSIONS `users` / `config` / `audit`); this page only hides what would be refused.
// A request ended by a scope change (aborted, or answered for an older scope) shows nothing and keeps no state.

function useJson(path, deps = []) {
  const [state, setState] = useState({ loading: true, data: null, error: '' })
  const reload = () => {
    setState(s => ({ ...s, loading: true }))
    apiFetch(path).then(r => r.json().then(d => setState({ loading: false, data: r.ok ? d : null, error: r.ok ? '' : (d.error || `HTTP ${r.status}`) })))
      .catch(unlessScopeChanged(e => setState({ loading: false, data: null, error: e.message || 'unavailable' })))
  }
  useEffect(reload, deps)
  return [state, reload]
}

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined })
  const d = await r.json().catch(e => { if (isScopeChange(e)) throw e; return {} })
  if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`)
  return d
}

function Panel({ title, children, testid }) {
  return (
    <section className="rounded-lg border border-white/5 p-4 text-sm text-gray-300 space-y-3" data-testid={testid}>
      <h1 className="text-lg font-bold text-white">{title}</h1>
      {children}
    </section>
  )
}

function Notice({ error }) {
  return error ? <Alert>{error}</Alert> : null
}

export function AdminGate({ children }) {
  const user = useStore(s => s.user)
  if (user?.role !== 'admin') {
    return <Panel title="Admin" testid="admin-refused"><p className="text-gray-500">The Admin area is for admins.</p></Panel>
  }
  return children
}

export function AdminHome() {
  const ctx = useStore(s => s.catalogContext)
  return (
    <Panel title="Admin console" testid="admin-home">
      <p className="text-xs text-gray-500">Install mode: <b className="text-gray-300" data-testid="install-mode">{ctx?.mode || '…'}</b>
        {ctx?.mode === 'local' ? <InfoTip className="ml-1" label="About local mode">{' — one person on loopback; namespaces and grants take effect in shared mode.'}</InfoTip> : ''}</p>
      {/* the one Admin console of a plain install: the R1 pages and the instance Settings pages, grouped by task (ds/adminLayout.js) */}
      <ConsoleGroups sections={adminSections('plain')} />
    </Panel>
  )
}

// One Users page for both modes: the same component serves /account/users in shared mode (pages/account/Users.jsx).
export function AdminUsers() {
  return <UsersConsole />
}

const INPUT = 'bg-white/5 px-2 py-1 rounded'
const BTN = 'px-3 py-1 rounded bg-cyan-500/20'

// A labelled field: the label sits above the control so a column never drifts from its input.
function Field({ label, children, grow }) {
  return (
    <label className={`flex flex-col gap-1 text-xs text-gray-500 ${grow ? 'flex-1 min-w-[10rem]' : ''}`}>
      <span>{label}</span>{children}
    </label>
  )
}

function Section({ title, hint, children }) {
  return (
    <div className="border-t border-white/5 pt-3 space-y-2">
      <div className="flex items-center gap-1.5"><h2 className="text-sm font-bold text-white">{title}</h2>
        {hint && <InfoTip label={`About ${title}`}>{hint}</InfoTip>}</div>
      {children}
    </div>
  )
}

// A name first, its id smaller and monospace after it.
function NameId({ name, id, bold }) {
  return <span>{bold ? <b>{name}</b> : name} <span className="text-[10px] text-gray-600 font-mono">{id}</span></span>
}

// Each node's summary (runs, this month's spend, saved budget) and connector `mirror` fact from the Catalog's own node
// answer. A node whose answer is refused or still loading has no entry.
function useNodeInfo(nodes, version = 0) {
  const [info, setInfo] = useState({})
  const key = nodes.map(n => n.id).join(',')
  useEffect(() => {
    let live = true
    Promise.all(nodes.map(n => apiFetch(`/api/catalog/nodes/${encodeURIComponent(n.id)}`)
      .then(r => (r.ok ? r.json() : null)).then(d => [n.id, d ? { summary: d.summary || null, mirror: d.mirror || null } : null]).catch(() => [n.id, null])))
      .then(rows => { if (live) setInfo(Object.fromEntries(rows.filter(([, v]) => v))) })
    return () => { live = false }
  }, [key, version])
  return info
}

function useNsSummaries(namespaces, version = 0) {
  const info = useNodeInfo(namespaces, version)
  return Object.fromEntries(Object.entries(info).filter(([, v]) => v.summary).map(([k, v]) => [k, v.summary]))
}

// principal_kind per "principal|scope" from the per-node grants (the admin list does not carry it), and name + kind of
// each asset a grant is on. Missing answers leave the guess from the id.
function useGrantContext(nodes, grants, version) {
  const [notes, fail] = useFailNotes()
  const [kinds, setKinds] = useState({})
  const [assets, setAssets] = useState({})
  const nodeKey = nodes.map(n => n.id).join(',')
  useEffect(() => {
    let live = true
    Promise.all(nodes.map(n => apiFetch(`/api/catalog/nodes/${encodeURIComponent(n.id)}/grants`).then(r => (r.ok ? r.json() : null)).catch(fail('principal kinds'))))
      .then(rows => { if (live) setKinds(Object.fromEntries(rows.flatMap(d => (d?.grants || []).map(g => [`${g.principal}|${g.scope}`, g.principal_kind])))) })
    return () => { live = false }
  }, [nodeKey, version])
  const assetIds = [...new Set(grants.map(g => g.scope).filter(sc => /^asset_/.test(sc)))]
  const assetKey = assetIds.join(',')
  useEffect(() => {
    let live = true
    Promise.all(assetIds.map(id => apiFetch(`/api/catalog/assets/${encodeURIComponent(id)}`).then(r => (r.ok ? r.json() : null)).then(d => [id, d ? { kind: d.kind, name: d.name } : null]).catch(() => [id, null])))
      .then(rows => { if (live) setAssets(Object.fromEntries(rows.filter(([, v]) => v))) })
    return () => { live = false }
  }, [assetKey])
  return { kinds, assets, notes }
}

function KindBadge({ children, tone = 'bg-white/10 text-gray-300' }) {
  return <span className={`mr-1.5 px-1.5 py-0.5 rounded text-[10px] ${tone}`}>{children}</span>
}

// The Namespaces console (tree, detail tabs, create / rename / delete / assign runs) lives in NamespaceConsole.jsx;
// /admin/namespaces keeps this export.
export function AdminNamespaces() {
  return <NamespaceConsole />
}

export function AdminGrants() {
  const [{ data, error }, reload] = useJson('/api/admin/catalog/grants')
  const [{ data: tree }] = useJson('/api/catalog/tree')
  const [{ data: users }] = useJson('/api/auth/users')
  const [form, setForm] = useState({ whoKind: 'user', principal: '', onKind: 'node', node: '', assetKind: 'agent', assetQuery: '', asset: '', privilege: 'read' })
  const [groups, setGroups] = useState([])
  const [found, setFound] = useState([])
  useEffect(() => { let live = true; accountApi.principals({ kind: 'group' }).then(l => { if (live) setGroups(l) }).catch(unlessScopeChanged(e => setMsg(`Groups not loaded: ${e.message}`))); return () => { live = false } }, [])
  useEffect(() => {
    if (form.onKind !== 'asset' || form.assetQuery.trim().length < 2) { setFound([]); return undefined }
    let live = true
    const t = setTimeout(() => {
      apiFetch(`/api/catalog/search?q=${encodeURIComponent(form.assetQuery.trim())}&kind=${encodeURIComponent(form.assetKind)}&limit=20`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json() }).then(d => { if (live) setFound(d.assets || []) }).catch(unlessScopeChanged(e => { if (live) setMsg(`Asset search failed: ${e.message}`) }))
    }, 300)
    return () => { live = false; clearTimeout(t) }
  }, [form.onKind, form.assetKind, form.assetQuery])
  const [check, setCheck] = useState({ user: '', node: '', result: null })
  const [msg, setMsg] = useState('')
  const nodes = (tree?.nodes || []).filter(n => n.kind === 'catalog' || n.kind === 'namespace')
  const nameOf = id => nodes.find(n => n.id === id)?.name || id
  const userList = Array.isArray(users) ? users : []
  const set = k => e => setForm(f => ({ ...f, [k]: e.target.value }))
  const grant = () => send('PUT', '/api/admin/catalog/grants', { principal: form.principal, scope: formScope(form), privilege: form.privilege }).then(() => { setMsg(''); reload() }).catch(unlessScopeChanged(e => setMsg(e.message)))
  const revoke = async g => { if (await askConfirm({ title: 'Revoke this grant?', body: `${g.principal} loses their access on ${g.scope}. You can grant it again later.`, confirmLabel: 'Revoke grant', danger: true })) doRevoke(g) }
  const doRevoke = g => apiFetch(`/api/admin/catalog/grants?principal=${encodeURIComponent(g.principal)}&scope=${encodeURIComponent(g.scope)}`, { method: 'DELETE' })
    .then(r => { if (!r.ok) throw new Error(errorWords({ status: r.status })); reload() }).catch(unlessScopeChanged(e => setMsg(e.message)))
  const effective = () => apiFetch(`/api/admin/catalog/effective?user=${encodeURIComponent(check.user)}&node=${encodeURIComponent(check.node)}`)
    .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json() }).then(d => setCheck(c => ({ ...c, result: d }))).catch(unlessScopeChanged(e => setMsg(`Access check failed: ${e.message}`)))
  const userField = (label, aria, value, onChange) => (
    <Field label={label} grow>
      {userList.length
        ? <select aria-label={aria} className={INPUT} value={value} onChange={onChange}><option value="">User…</option>{userList.map(u => <option key={u.username} value={u.username}>{u.username}</option>)}</select>
        : <input aria-label={aria} className={INPUT} value={value} onChange={onChange} placeholder="user" />}
    </Field>
  )
  const nodeField = (label, aria, value, onChange) => (
    <Field label={label} grow>
      {nodes.length
        ? <select aria-label={aria} className={INPUT} value={value} onChange={onChange}><option value="">Catalog or namespace…</option>{nodes.map(n => <option key={n.id} value={n.id}>{n.name}</option>)}</select>
        : <input aria-label={aria} className={`${INPUT} font-mono`} value={value} onChange={onChange} placeholder="cat_… or ns_…" />}
    </Field>
  )
  const grants = data?.grants || []
  const info = useNodeInfo(nodes, 0)
  const { kinds, assets, notes: contextNotes } = useGrantContext(nodes, grants, grants.length)
  const ctx = { nodes: Object.fromEntries((tree?.nodes || []).map(n => [n.id, n])), assets, kinds,
    mirrors: Object.fromEntries(Object.entries(info).filter(([, v]) => v.mirror).map(([k, v]) => [k, v.mirror])) }
  const rows = grants.map(g => ({ g, r: grantRow(g, ctx) }))
  const gf = useTableFilter(rows, ['r.who', 'r.whoLabel', 'r.onKind', 'r.onName', 'r.onId', 'r.onDetail', 'r.can', 'r.by', 'r.when'], { noun: 'grant' })
  return (
    <Panel title="Grants" testid="admin-grants">
      <Notice error={error || msg} />
      <LoadNotes notes={contextNotes} />
      <p className="text-xs text-gray-500" data-testid="grants-rules">What a grant is <InfoTip label="What a grant is and how grants combine">{GRANTS_INTRO} It lets them browse, read, see content in, or manage it and everything below it. {GRANTS_RULES}</InfoTip></p>
      <Section title="Current grants">
        {grants.length === 0
          ? <p className="text-xs text-gray-500" data-testid="no-grants">No grants yet. Add one below to give a user access.</p>
          : (
            <>
            {gf.bar}
            <table className="w-full text-xs">
              <thead><tr className="text-left text-gray-500"><th className="pb-1 font-normal">Who</th><th className="pb-1 font-normal">On</th><th className="pb-1 font-normal">Can</th><th className="pb-1 font-normal">By</th><th className="pb-1 font-normal">Action</th></tr></thead>
              <tbody>{gf.shown.map(({ g, r }) => (
                <tr key={r.key} className="border-t border-white/5 align-top" data-testid={`grant-${r.key}`}>
                  <td className="py-1"><KindBadge>{r.whoLabel}</KindBadge>{r.who}</td>
                  <td className="py-1"><KindBadge>{r.onKind}</KindBadge><NameId name={r.onName} id={r.onId} />
                    {r.onDetail && <span className="ml-1 text-gray-500">{r.onDetail}</span>}</td>
                  <td className="py-1">{r.can}</td>
                  <td className="py-1">{r.by}{r.when && <span className="block text-[10px] text-gray-500">{r.when}</span>}</td>
                  <td className="py-1">{r.locked
                    ? <span className="text-gray-500" title="Written by a connector; change it in the source" data-testid="grant-locked">{r.lockedText}</span>
                    : <button type="button" className="text-red-300" aria-label={`Revoke the grant of ${g.principal} on ${g.scope}`} onClick={() => revoke(g)}>Revoke</button>}</td></tr>))}</tbody>
            </table>
            </>
          )}
      </Section>
      <Section title="Add a grant">
        <form className="flex flex-wrap gap-2 items-end" onSubmit={e => { e.preventDefault(); grant() }}>
          <Field label="Who">
            <select aria-label="Who kind" className={INPUT} value={form.whoKind} onChange={e => setForm(f => ({ ...f, whoKind: e.target.value, principal: '' }))}>
              {WHO_KINDS.map(w => <option key={w.id} value={w.id} disabled={!w.enabled} title={w.reason}>{w.label}{w.enabled ? '' : ' (not yet)'}</option>)}
            </select>
          </Field>
          {form.whoKind === 'group'
            ? (
              <Field label="Group" grow>
                {groups.length
                  ? <select aria-label="Group" className={INPUT} value={form.principal} onChange={set('principal')}><option value="">Group…</option>{groups.map(gr => <option key={gr.id} value={gr.id}>{gr.display_name}</option>)}</select>
                  : <input aria-label="Group" className={`${INPUT} font-mono`} value={form.principal} onChange={set('principal')} placeholder="grp_…" />}
              </Field>
            )
            : userField('Person', 'User', form.principal, set('principal'))}
          <Field label="On">
            <select aria-label="On kind" className={INPUT} value={form.onKind} onChange={set('onKind')}>
              <option value="node">Catalog or namespace</option><option value="asset">Asset</option>
            </select>
          </Field>
          {form.onKind === 'asset'
            ? (
              <>
                <Field label="Asset kind">
                  <select aria-label="Asset kind" className={INPUT} value={form.assetKind} onChange={e => setForm(f => ({ ...f, assetKind: e.target.value, asset: '' }))}>
                    {ASSET_KINDS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
                  </select>
                </Field>
                <Field label="Find asset" grow>
                  <input aria-label="Find asset" className={INPUT} value={form.assetQuery} onChange={set('assetQuery')} placeholder="Type 2+ letters of its name" />
                </Field>
                <Field label="Asset">
                  <select aria-label="Asset" className={INPUT} value={form.asset} onChange={set('asset')}>
                    <option value="">{found.length ? 'Pick one…' : 'None found'}</option>
                    {found.map(a => <option key={a.id} value={a.id}>{a.name}{a.path ? ` · ${a.path}` : ''}</option>)}
                  </select>
                </Field>
              </>
            )
            : nodeField('Catalog or namespace', 'Scope id', form.node, set('node'))}
          <Field label="Can">
            <select aria-label="Privilege" className={INPUT} value={form.privilege} onChange={set('privilege')}>
              {PRIVILEGES.map(p => <option key={p}>{p}</option>)}
              {PLANNED_VERBS.map(v => <option key={v.id} disabled title={v.reason}>{v.label} (planned)</option>)}
            </select>
          </Field>
          <button className={BTN} disabled={!canGrant(form)}>Grant</button>
        </form>
        <p className="text-[11px] text-gray-500">Agents and service principals <InfoTip label="Why agents cannot be granted directly">Agents and service principals cannot be granted directly yet: an agent acts with the access of the person it acts for. Can: browse, read, content and manage exist today; use, invoke and delegate are planned (slice A1 of the access control plan).</InfoTip> <NoCell id="grants.verbs" label="use, invoke, delegate not available yet" /></p>
      </Section>
      <Section title="Effective permission" hint="Check what a user can do on a node, and which grant decides it.">
        <div className="flex flex-wrap gap-2 items-end" data-testid="effective-check">
          {userField('Who', 'Check user', check.user, e => setCheck(c => ({ ...c, user: e.target.value })))}
          {nodeField('On', 'Check node', check.node, e => setCheck(c => ({ ...c, node: e.target.value })))}
          <Field label="Acting for" grow>
            <select aria-label="Acting for" className={INPUT} disabled title="Planned: slice A1 of the access control plan"><option>Planned: agent acting for a person</option></select>
          </Field>
          <button className="px-3 py-1 rounded bg-white/10" onClick={effective}>Check</button>
        </div>
        <p className="text-[11px] text-gray-500" data-testid="effective-planned">Checking an agent or tool <InfoTip label="About checking an agent">Checking an agent, or a tool such as Bash, for a person it acts for is planned. Every person or agent in the chain must be allowed, so an agent never goes beyond the person it acts for.</InfoTip> <NoCell id="grants.acting_for" label="not available yet (slice A1)" /></p>
        {check.result && <p className="text-xs text-gray-300" data-testid="effective-result">
          {check.result.error || describeEffective(check.result.effective, nameOf)}</p>}
      </Section>
    </Panel>
  )
}

export function AdminBudgets() {
  const [{ data, error }] = useJson('/api/catalog/tree')
  const [msg, setMsg] = useState('')
  const [values, setValues] = useState({})
  const [version, setVersion] = useState(0)
  const namespaces = (data?.nodes || []).filter(n => n.kind === 'namespace')
  const sums = useNsSummaries(namespaces, version)
  const bf = useTableFilter(namespaces, ['name', 'id'], { noun: 'namespace' })
  const save = id => {
    const raw = String(values[id] ?? '').trim()
    if (raw === '' || !Number.isFinite(Number(raw))) { setMsg('Enter a monthly amount in USD to save a budget.'); return }  // empty is not $0
    return send('PUT', `/api/admin/catalog/namespaces/${id}/budget`, { monthly_usd: Number(raw) })
      .then(() => { setMsg(''); setVersion(v => v + 1) }).catch(unlessScopeChanged(e => setMsg(e.message)))
  }
  return (
    <Panel title="Budgets" testid="admin-budgets">
      <Notice error={error || msg} />
      <p className="text-xs text-gray-500">Monthly budgets <InfoTip label="About budgets">Monthly budgets per namespace are shown against this month's spend in the Catalog. They do not stop requests yet.</InfoTip></p>
      {bf.bar}
      <ul className="text-xs space-y-3">
        {bf.shown.map(n => {
          const r = budgetRow(sums[n.id])
          return (
            <li key={n.id} className="flex flex-wrap gap-x-4 gap-y-1 items-end">
              <span className="w-48"><NameId name={n.name} id={n.id} /></span>
              <span className="w-40">
                <span className="block text-gray-500">This month</span>
                <span className={r.over ? 'text-red-300' : ''}>{usd(r.spend)}</span>
                <span className="block text-[10px] text-gray-500" data-testid={`budget-caption-${n.id}`}>{budgetCaption(r)}</span>
                {r.pct !== null && (
                  <span className="block h-1 mt-1 rounded bg-white/10" role="img" aria-label={`${r.pct}% of budget used`}>
                    <span className={`block h-1 rounded ${r.over ? 'bg-red-400' : 'bg-cyan-400'}`} style={{ width: `${r.pct}%` }} />
                  </span>
                )}
              </span>
              <Field label="Budget (USD / month)">
                <input aria-label={`Budget for ${n.name}`} className={`${INPUT} w-28`} type="number" min="0" step="1"
                  value={values[n.id] ?? ''} onChange={e => setValues(v => ({ ...v, [n.id]: e.target.value }))} placeholder={r.budget !== null ? String(r.budget) : 'USD / month'} />
              </Field>
              <button className={BTN} onClick={() => save(n.id)}>Save</button>
              <span className="text-gray-500" data-testid={`budget-source-${n.id}`}>{r.source}</span>
            </li>
          )
        })}
      </ul>
      <p className="text-[11px] text-gray-500" data-testid="budget-note">Budget source <InfoTip label="What budget source means">{BUDGET_NOTE}</InfoTip></p>
    </Panel>
  )
}

export function AdminAudit() {
  const [tab, setTab] = useState('actions')
  const [{ data, error }] = useJson('/api/audit?limit=100')
  const [signIns] = useJson('/api/auth/audit?limit=200')
  const logins = signInRows(signIns.data)
  const fLogins = useTableFilter(logins, ['who', 'word', 'ip', 'detail'], { noun: 'sign-in event' })
  return (
    <Panel title="Audit" testid="admin-audit">
      <div role="tablist" className="flex gap-1 text-xs font-mono">
        {[['actions', 'Actions'], ['signins', 'Sign-ins']].map(([id, label]) => (
          <button key={id} type="button" role="tab" data-testid={`audit-tab-${id}`} aria-selected={tab === id} onClick={() => setTab(id)}
            className={`px-3 py-1 rounded border ${tab === id ? 'border-cyan-400 text-white' : 'border-white/10 text-gray-400 hover:text-white'}`}>{label}</button>
        ))}
      </div>
      {tab === 'actions' ? (
        <>
          <Notice error={error} />
          <table className="w-full text-xs">
            <thead><tr className="text-left text-gray-500"><th>When</th><th>Who</th><th>Action</th><th>Detail</th></tr></thead>
            <tbody>{(Array.isArray(data) ? data : []).map(a => <tr key={a.id}><td>{a.timestamp}</td><td>{a.actor}</td><td className="font-mono">{a.action}</td><td>{a.detail}</td></tr>)}</tbody>
          </table>
        </>
      ) : (
        <div data-testid="audit-signins" className="space-y-2">
          <p className="text-[11px] text-gray-500">{SIGN_IN_NOTE}</p>
          <Notice error={signIns.error} />
          {!signIns.error && !logins.length ? <p className="text-xs text-gray-500">{signIns.loading ? 'Loading sign-ins…' : 'No sign-in events recorded.'}</p> : null}
          {logins.length ? (
            <>
              {fLogins.bar}
              <table className="w-full text-xs">
                <thead><tr className="text-left text-gray-500"><th>When</th><th>Who</th><th>Event</th><th>From</th><th>Detail</th></tr></thead>
                <tbody>{fLogins.shown.map(l => (
                  <tr key={l.key}><td>{l.when ? new Date(l.when).toLocaleString() : '-'}</td><td>{l.who}</td>
                    <td className={l.failed ? 'text-red-300' : ''}>{l.word}</td><td className="font-mono">{l.ip || '-'}</td><td>{l.detail}</td></tr>))}</tbody>
              </table>
            </>
          ) : null}
        </div>
      )}
    </Panel>
  )
}
