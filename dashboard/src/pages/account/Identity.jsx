import { useEffect, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import useTableFilter from '../../components/ds/TableFilter'
import { BTN, day } from '../workspace/panels'
import { accountApi, replicasMessage } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { AccountGate, PageHeader } from './common'
import Alert from '../../components/ds/Alert'
import { DraftBox, DriftPanel } from './IdentityPreview'
import AutomaticIdentity from './AutomaticIdentity'
import OwnerChip, { OwnerSelect } from '../../components/ds/OwnerChip'
import { draftKey, emptyDraft, previewBody, refusalText, saveCalls, stageRoleRemove, stageRoleSet, stageWsRemove, stageWsSet } from '../../ds/identityPreview'

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const SECTION = 'rounded-lg border border-white/5 p-4 space-y-3'
const FIELDS = [
  { name: 'provider_name', label: 'Provider name', help: 'Shown on the sign-in button; fixed once people have signed in.' },
  { name: 'issuer', label: 'Issuer URL', help: 'https only (http on this machine for a test provider).' },
  { name: 'client_id', label: 'Client id' },
  { name: 'client_secret_ref', label: 'Client secret reference',
    help: 'Where the server reads the secret: env:CC_OIDC_<NAME> or file:<path in the secrets directory>. The secret itself is never entered here.' },
  { name: 'scopes', label: 'Scopes' },
]

function useAction() {
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const run = async (fn, ok) => {
    setErr('')
    try { const out = await fn(); setMsg(typeof ok === 'function' ? ok(out) : ok); return out } catch (e) {
      if (!isScopeChange(e)) { setMsg(''); setErr(e.message || 'failed') }
      return null
    }
  }
  return { msg, err, run }
}

function Notes({ a }) {
  return (<>
    {a.err && <Alert>{a.err}</Alert>}
    {a.msg && <p className="text-xs text-emerald-300" role="status">{a.msg}</p>}
  </>)
}

function SettingsPanel({ data, reload }) {
  const [values, setValues] = useState(null)
  const a = useAction()
  useEffect(() => {
    if (data) setValues({ ...Object.fromEntries(FIELDS.map(f => [f.name, data[f.name] ?? ''])), sso_enabled: !!data.sso_enabled })
  }, [data])
  if (!values) return null
  const save = e => {
    e.preventDefault()
    const changes = {}
    for (const k of Object.keys(values)) {
      const v = typeof values[k] === 'string' ? values[k].trim() : values[k]
      if (v !== (data[k] ?? '')) changes[k] = v
    }
    if (!Object.keys(changes).length) { a.run(async () => ({}), 'Nothing changed'); return }
    a.run(() => accountApi.identityPutSettings(changes), 'Saved').then(out => { if (out) reload() })
  }
  return (
    <form onSubmit={save} className={SECTION} data-testid="identity-settings" noValidate>
      <h2 className="text-sm font-bold text-gray-200">Single sign-on (OpenID Connect)</h2>
      {FIELDS.map(f => (
        <div key={f.name} className="grid grid-cols-[14rem_1fr] gap-3 items-start">
          <label htmlFor={`id-${f.name}`} className="text-xs text-gray-400 pt-1.5">{f.label}</label>
          <div>
            <input id={`id-${f.name}`} className={INPUT} value={values[f.name]} autoComplete="off"
              onChange={e => setValues(v => ({ ...v, [f.name]: e.target.value }))} />
            {f.help && <div className="mt-1 text-[11px] text-gray-600">{f.help}</div>}
          </div>
        </div>
      ))}
      <div className="grid grid-cols-[14rem_1fr] gap-3 items-start">
        <label htmlFor="id-sso_enabled" className="text-xs text-gray-400">Sign-in with SSO</label>
        <div>
          <input id="id-sso_enabled" type="checkbox" checked={values.sso_enabled}
            onChange={e => setValues(v => ({ ...v, sso_enabled: e.target.checked }))} />
          <span className="ml-2 text-xs text-gray-300">enabled</span>
          <div className="mt-1 text-[11px] text-gray-600">SSO and passwords <InfoTip label="How SSO affects passwords">While SSO is on, only break-glass accounts sign in with a password. The first time it is turned on, the current admins become break-glass.</InfoTip></div>
        </div>
      </div>
      <Notes a={a} />
      <div className="flex items-center gap-3">
        <button type="submit" className={BTN}>Save</button>
        {data.updated_at && <span className="text-[11px] text-gray-600">Last changed {String(data.updated_at).slice(0, 16).replace('T', ' ')}{data.updated_by ? ` by ${data.updated_by}` : ''}</span>}
      </div>
    </form>
  )
}

function ScimPanel({ active, reload }) {
  const a = useAction()
  const [token, setToken] = useState('')
  const [confirm, setConfirm] = useState(false)
  return (
    <section className={SECTION} data-testid="identity-scim">
      <h2 className="text-sm font-bold text-gray-200">SCIM provisioning</h2>
      <p className="text-xs text-gray-400">Point the provider at <span className="font-mono">/scim/v2</span> on this server with a bearer token. {active ? 'A token is active.' : 'No token yet.'}</p>
      {token && (
        <div className="rounded border border-amber-500/30 bg-amber-500/5 p-3 space-y-1" data-testid="scim-token-once">
          <div className="text-xs text-amber-200">Copy this token now; it is not shown again.</div>
          <code className="block break-all font-mono text-xs text-gray-100 select-all">{token}</code>
          <button type="button" className={BTN} onClick={() => setToken('')}>Done</button>
        </div>
      )}
      <Notes a={a} />
      <button type="button" className={BTN} onClick={() => (active ? setConfirm(true) : a.run(accountApi.identityScimToken, '').then(o => { if (o) { setToken(o.token); reload() } }))}>
        {active ? 'Rotate token' : 'Create token'}
      </button>
      {confirm && (
        <ConfirmDialog title="Rotate SCIM token" danger confirmLabel="Rotate"
          body="The current token stops working at once; update the provider with the new one."
          onConfirm={() => accountApi.identityScimToken()}
          onClose={out => { setConfirm(false); if (out) { setToken(out.token); reload() } }} />
      )}
    </section>
  )
}

function MappingForm({ fields, onSubmit, label }) {
  const [v, setV] = useState({})
  return (
    <form className="flex flex-wrap items-end gap-2" onSubmit={e => { e.preventDefault(); onSubmit(v) }}>
      {fields.map(f => (
        <label key={f.name} className="text-[11px] text-gray-500">{f.label}
          <select className={INPUT + ' mt-1 min-w-[10rem]'} value={v[f.name] || ''} onChange={e => setV(x => ({ ...x, [f.name]: e.target.value }))}>
            <option value="">Choose…</option>
            {f.options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        </label>
      ))}
      <button type="submit" className={BTN} disabled={fields.some(f => !v[f.name])}>{label}</button>
    </form>
  )
}

function MappingsPanel({ groups, workspaces, loadErrors = [], groupMappings, roleMappings, reload }) {
  const a = useAction()
  const [draft, setDraft] = useState(emptyDraft)
  const [preview, setPreview] = useState(null)
  const [previewedKey, setPreviewedKey] = useState('')
  const [busy, setBusy] = useState(false)
  const gname = id => (groups.find(g => g.id === id) || {}).display_name || id
  const wname = id => (workspaces.find(w => w.id === id) || {}).name || id
  const gopts = groups.map(g => ({ value: g.id, label: g.display_name }))
  const gmf = useTableFilter(groupMappings, [m => gname(m.group), m => wname(m.workspace), 'ws_role'], { noun: 'mapping' })
  const rmf = useTableFilter(roleMappings, [m => gname(m.group), 'role'], { noun: 'mapping' })
  // Every edit is staged first: changing the draft drops the old preview, so Save only ever follows a preview of this exact draft.
  const edit = fn => { setDraft(d => fn(d)); setPreview(null); setPreviewedKey('') }
  const wsRemoving = m => draft.ws_remove.some(r => r.group === m.group && r.workspace === m.workspace)
  const roleRemoving = m => draft.role_remove.some(r => r.group === m.group)
  const runPreview = async () => {
    const key = draftKey(draft)
    setBusy(true)
    const out = await a.run(() => accountApi.identityPreviewMappings(previewBody(draft)).catch(e => { throw new Error(refusalText(e.message)) }), 'Previewed; nothing is saved yet')
    setBusy(false)
    if (out) { setPreview(out); setPreviewedKey(key) }
  }
  const runSave = async () => {
    setBusy(true)
    for (const [fn, ...args] of saveCalls(draft)) {
      if (!(await a.run(() => accountApi[fn](...args), 'Saved; memberships updated'))) break
    }
    setBusy(false)
    setDraft(emptyDraft()); setPreview(null); setPreviewedKey('')
    reload()
  }
  return (
    <section className={SECTION} data-testid="identity-mappings">
      {loadErrors.map(m => <p key={m} className="text-red-300 text-xs" role="alert">Could not load {m}</p>)}
      <h2 className="text-sm font-bold text-gray-200">Group to workspace mappings</h2>
      <p className="text-xs text-gray-400">Group mappings <InfoTip label="How group mappings work">Members of the group get the role in the workspace; removing a mapping removes only the memberships it granted. Changes are staged, previewed for who would be affected, then saved.</InfoTip></p>
      {gmf.bar}
      <table className="w-full text-xs">
        <tbody>
          {groupMappings.length === 0 && <tr><td className="text-gray-600 py-1">No mappings</td></tr>}
          {gmf.shown.map(m => (
            <tr key={m.group + m.workspace} className={'border-t border-white/5' + (wsRemoving(m) ? ' opacity-50 line-through' : '')}>
              <td className="py-1 text-gray-200">{gname(m.group)}</td><td className="text-gray-400">{wname(m.workspace)}</td>
              <td className="font-mono text-gray-400">{m.ws_role}</td>
              <td className="text-right"><button type="button" className="text-[11px] font-mono text-red-300"
                onClick={() => edit(d => stageWsRemove(d, groupMappings, m))}>{wsRemoving(m) ? 'Undo remove' : 'Remove'}</button></td>
            </tr>
          ))}
        </tbody>
      </table>
      <MappingForm label="Stage mapping" onSubmit={v => edit(d => stageWsSet(d, groupMappings, { group: v.group, workspace: v.workspace, ws_role: v.ws_role }))}
        fields={[{ name: 'group', label: 'Group', options: gopts },
          { name: 'workspace', label: 'Workspace', options: workspaces.map(w => ({ value: w.id, label: w.name })) },
          { name: 'ws_role', label: 'Role', options: [{ value: 'admin', label: 'admin' }, { value: 'operator', label: 'operator' }, { value: 'viewer', label: 'viewer' }] }]} />
      <h2 className="text-sm font-bold text-gray-200 pt-2">Group to organization role</h2>
      <p className="text-xs text-gray-400">Role resolution <InfoTip label="How the role is chosen">A person signs in with the highest role any of their groups maps to, otherwise viewer. Hand-made accounts keep their own role.</InfoTip></p>
      {rmf.bar}
      <table className="w-full text-xs">
        <tbody>
          {roleMappings.length === 0 && <tr><td className="text-gray-600 py-1">No mappings</td></tr>}
          {rmf.shown.map(m => (
            <tr key={m.group} className={'border-t border-white/5' + (roleRemoving(m) ? ' opacity-50 line-through' : '')}>
              <td className="py-1 text-gray-200">{gname(m.group)}</td><td className="font-mono text-gray-400">{m.role}</td>
              <td className="text-right"><button type="button" className="text-[11px] font-mono text-red-300"
                onClick={() => edit(d => stageRoleRemove(d, roleMappings, m))}>{roleRemoving(m) ? 'Undo remove' : 'Remove'}</button></td>
            </tr>
          ))}
        </tbody>
      </table>
      <MappingForm label="Stage role" onSubmit={v => edit(d => stageRoleSet(d, roleMappings, { group: v.group, role: v.role }))}
        fields={[{ name: 'group', label: 'Group', options: gopts },
          { name: 'role', label: 'Role', options: ['admin', 'operator', 'viewer'].map(r => ({ value: r, label: r })) }]} />
      <DraftBox draft={draft} gname={gname} wname={wname} previewedKey={previewedKey} preview={preview} busy={busy}
        onPreview={runPreview} onSave={runSave} onClear={() => edit(() => emptyDraft())} />
      <Notes a={a} />
    </section>
  )
}

function BreakGlassPanel({ rows, reload }) {
  const a = useAction()
  const [name, setName] = useState('')
  const [removing, setRemoving] = useState(null)
  const f = useTableFilter(rows, ['username'], { noun: 'account' })
  return (
    <section className={SECTION} data-testid="identity-break-glass">
      <h2 className="text-sm font-bold text-gray-200">Break-glass accounts</h2>
      <p className="text-xs text-gray-400">Break-glass accounts <InfoTip label="What break-glass means">Dashboard accounts that may still sign in with a password while SSO is on (for when the provider is down).</InfoTip></p>
      {f.bar}
      <ul className="text-xs space-y-1">
        {rows.length === 0 && <li className="text-gray-600">None</li>}
        {f.shown.map(r => (
          <li key={r.username} className="flex items-center gap-3">
            <span className="text-gray-200 font-mono">{r.username}</span><span className="text-gray-600">since {day(r.created_at)}</span>
            <button type="button" className="text-[11px] font-mono text-red-300"
              onClick={() => setRemoving(r)}>Remove</button>
          </li>
        ))}
      </ul>
      <form className="flex gap-2" onSubmit={e => { e.preventDefault(); a.run(() => accountApi.identityPutBreakGlass(name.trim()), 'Added').then(o => { if (o) { setName(''); reload() } }) }}>
        <input className={INPUT + ' max-w-xs'} value={name} placeholder="dashboard username" aria-label="Break-glass username" onChange={e => setName(e.target.value)} />
        <button type="submit" className={BTN} disabled={!name.trim()}>Add</button>
      </form>
      <Notes a={a} />
      {removing && (
        <ConfirmDialog title="Remove break-glass account" danger confirmLabel="Remove"
          body={<>Remove <b>{removing.username}</b>? It can no longer sign in with a password while SSO is on. The server refuses removing the last break-glass admin while SSO is on.</>}
          onConfirm={() => accountApi.identityDeleteBreakGlass(removing.username)}
          onClose={out => { setRemoving(null); if (out) { a.run(async () => out, 'Removed'); reload() } }} />
      )}
    </section>
  )
}

function ServicePrincipalsPanel({ rows, reload }) {
  const a = useAction()
  const [name, setName] = useState('')
  const [made, setMade] = useState(null)
  const [owner, setOwner] = useState('')
  const [revoking, setRevoking] = useState(null)
  const f = useTableFilter(rows, ['name', 'client_id', r => (r.revoked_at ? 'revoked' : r.status)], { noun: 'service principal' })
  return (
    <section className={SECTION} data-testid="identity-service-principals">
      <h2 className="text-sm font-bold text-gray-200">Service principals</h2>
      <p className="text-xs text-gray-400">Service accounts <InfoTip label="What service accounts are">Automation identities that trade a client id and secret for a 15-minute workspace token.</InfoTip></p>
      {made && (
        <div className="rounded border border-amber-500/30 bg-amber-500/5 p-3 space-y-1" data-testid="sp-secret-once">
          <div className="text-xs text-amber-200">Copy the secret now; it is not shown again.</div>
          <div className="font-mono text-xs text-gray-300">client id <span className="select-all">{made.client_id}</span></div>
          <code className="block break-all font-mono text-xs text-gray-100 select-all">{made.client_secret}</code>
          <button type="button" className={BTN} onClick={() => setMade(null)}>Done</button>
        </div>
      )}
      {f.bar}
      <ul className="text-xs space-y-1">
        {rows.length === 0 && <li className="text-gray-600">None</li>}
        {f.shown.map(r => (
          <li key={r.client_id} className="flex items-center gap-3">
            <span className="text-gray-200">{r.name}</span><span className="font-mono text-gray-500">{r.client_id}</span>
            <span className="text-gray-600">{r.revoked_at ? 'revoked' : r.status}</span>
            <OwnerChip chip={r.owner_chip} />
            {!r.revoked_at && <OwnerSelect value={r.owner_principal_id || ''} label={`Owner of ${r.name}`} testid={`sp-owner-${r.client_id}`} disabled={a.busy}
              onChange={id => a.run(() => accountApi.identitySetServicePrincipalOwner(r.principal_id, id), replicasMessage).then(o => { if (o) reload() })} />}
            {!r.revoked_at && <button type="button" className="text-[11px] font-mono text-red-300" onClick={() => setRevoking(r)}>Revoke</button>}
          </li>
        ))}
      </ul>
      <form className="flex gap-2" onSubmit={e => { e.preventDefault(); a.run(() => accountApi.identityCreateServicePrincipal(name.trim(), owner), 'Created').then(o => { if (o) { setMade(o); setName(''); setOwner(''); reload() } }) }}>
        <input className={INPUT + ' max-w-xs'} value={name} placeholder="name" aria-label="Service principal name" onChange={e => setName(e.target.value)} />
        <OwnerSelect value={owner} onChange={setOwner} label="Owner of the new service principal" testid="sp-new-owner" />
        <button type="submit" className={BTN} disabled={!name.trim()}>Create</button>
      </form>
      <Notes a={a} />
      {revoking && (
        <ConfirmDialog title="Revoke service principal" danger confirmLabel="Revoke"
          body={<>Revoke <b>{revoking.name}</b>? Its tokens are refused on every proxy.</>}
          onConfirm={() => accountApi.identityRevokeServicePrincipal(revoking.client_id)}
          onClose={out => { setRevoking(null); if (out) { a.run(async () => out, replicasMessage); reload() } }} />
      )}
    </section>
  )
}

// A failed read of the groups or workspaces is shown, not turned into an empty list (a scope change is not an error).
function loadFailed(e) {
  if (isScopeChange(e)) throw e
  return { items: [], error: e.message || 'unavailable' }
}

function DriftTab() {
  const [{ data, loading, error }] = useLoad(() => accountApi.identityDrift(), [])
  const [kind, setKind] = useState('')
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!data) return null
  return <DriftPanel res={data} kind={kind} onKind={setKind} />
}

function IdentityPage() {
  const [tab, setTab] = useState('setup')
  const [{ data, loading, error }, reload] = useLoad(() => Promise.all([
    accountApi.identitySettings(), accountApi.identityGroupMappings(), accountApi.identityRoleMappings(),
    accountApi.identityBreakGlass(), accountApi.identityServicePrincipals(),
    accountApi.principals({ kind: 'group' }).then(items => ({ items })).catch(loadFailed),
    accountApi.workspaces().then(items => ({ items })).catch(loadFailed),
  ]), [])
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!data) return null
  const [settings, groupMappings, roleMappings, breakGlass, sps, groups, workspaces] = data
  return (
    <div className="space-y-4 max-w-3xl" data-testid="account-identity">
      <PageHeader title="Identity" />
      <div className="flex gap-2" role="tablist" aria-label="Identity sections">
        {[['setup', 'Setup'], ['auto', 'Automatic identity'], ['drift', 'Drift']].map(([id, label]) => (
          <button key={id} type="button" role="tab" aria-selected={tab === id} data-testid={'identity-tab-' + id}
            className={'text-xs font-mono px-2 py-1 rounded ' + (tab === id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400')}
            onClick={() => setTab(id)}>{label}</button>
        ))}
      </div>
      {tab === 'drift' ? <DriftTab /> : tab === 'auto' ? <AutomaticIdentity /> : <>
      <SettingsPanel data={settings} reload={reload} />
      <MappingsPanel groups={groups.items} workspaces={workspaces.items}
        loadErrors={[groups.error && `groups: ${groups.error}`, workspaces.error && `workspaces: ${workspaces.error}`].filter(Boolean)} groupMappings={groupMappings} roleMappings={roleMappings} reload={reload} />
      <ScimPanel active={!!settings.scim_token_active} reload={reload} />
      <BreakGlassPanel rows={breakGlass} reload={reload} />
      <ServicePrincipalsPanel rows={sps} reload={reload} />
      </>}
    </div>
  )
}

export default function Identity() {
  return <AccountGate><IdentityPage /></AccountGate>
}
