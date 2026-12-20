import React, { useState } from 'react'
import { askConfirm } from './askConfirm'
import useLoad from './useLoad'
import { delegationApi } from '../../workspaceApi'
import { delegationRows, principalChoices, roleOptionsFor } from '../../ds/delegationsView'

const field = 'bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-xs max-w-[12rem]'
const iconButton = 'rounded border border-cyan-400/40 w-7 h-7 text-sm text-cyan-300 disabled:opacity-40 shrink-0'

// One delegations panel (D-E1): the delegated administrators of a scope, add from a select of known principals, remove.
// `list` loads {delegations, role_options, candidates}; `scopeKind`/`scopeId` name where a new one is granted; `base`
// is the POST/DELETE path. The server (Rust) decides; a refusal is shown as its reason code.
export default function DelegationsPanel({ title, list, scopeKind, scopeId, base, testid }) {
  const [{ data, loading, error }, reload] = useLoad(list, [scopeKind, scopeId])
  const [role, setRole] = useState('')
  const [principal, setPrincipal] = useState('')
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const roles = roleOptionsFor(data?.role_options, scopeKind)
  const chosenRole = role || roles[0]?.value || ''
  const people = principalChoices(data?.candidates, data?.delegations, chosenRole)
  const rows = delegationRows(data?.delegations, data?.role_options, data?.candidates)
    .filter(r => scopeKind === 'org' ? r.scope === 'Organization' : true)
  const run = async action => {
    setBusy(true); setFailure('')
    try { await action(); setPrincipal(''); reload() } catch (e) { setFailure(e.message) } finally { setBusy(false) }
  }
  return <section className="glass-card p-3 space-y-2" data-testid={testid || 'delegations-panel'}>
    <h3 className="font-bold text-sm">{title}</h3>
    {loading ? <p className="text-xs text-gray-400">Loading...</p> : null}
    {error || failure ? <p role="alert" className="text-xs text-red-300">{failure || error}</p> : null}
    <ul className="space-y-1">
      {rows.map(r => <li key={r.id} className="flex items-center gap-2 text-xs min-w-0">
        <span className="truncate" title={r.principal}>{r.who}</span>
        <span className="text-gray-400 shrink-0">{r.role}</span>
        <span className="text-gray-500 truncate" title={`Appointed by ${r.appointedBy} on ${r.appointedAt}`}>{r.appointedAt}</span>
        <button type="button" className={`${iconButton} ml-auto`} aria-label={`Remove ${r.who} as ${r.role}`} title={`Remove ${r.who} as ${r.role}`}
          disabled={busy} onClick={async () => { if (await askConfirm({ title: `Remove ${r.who} as ${r.role}?`, body: `${r.who} stops being a delegated administrator here (${r.role}). You can appoint them again later.`, confirmLabel: 'Remove', danger: true })) run(() => delegationApi.revoke(base, r.id)) }}>×</button>
      </li>)}
      {!loading && !rows.length ? <li className="text-xs text-gray-400">None appointed.</li> : null}
    </ul>
    {roles.length ? <form className="flex flex-wrap items-center gap-2" onSubmit={e => { e.preventDefault(); run(() => delegationApi.grant(base, { principal_id: principal, role: chosenRole, scope_kind: scopeKind, scope_id: scopeId })) }}>
      <select aria-label="Role" title={roles.find(o => o.value === chosenRole)?.summary || ''} className={field} value={chosenRole} onChange={e => setRole(e.target.value)}>
        {roles.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
      <select aria-label="Person" className={field} value={principal} onChange={e => setPrincipal(e.target.value)} required>
        <option value="">Choose a person</option>
        {people.map(p => <option key={p.value} value={p.value}>{p.label}</option>)}
      </select>
      <button className={iconButton} aria-label="Appoint" title="Appoint (the server checks your authority)" disabled={busy || !principal}>+</button>
    </form> : null}
  </section>
}
