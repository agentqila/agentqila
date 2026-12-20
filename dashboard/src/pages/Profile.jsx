import { useEffect, useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { apiFetch } from '../api'
import { useStore } from '../store'
import Alert from '../components/ds/Alert'
import ConfirmDialog from '../components/ds/ConfirmDialog'
import EmptyState from '../components/ds/EmptyState'
import StatusBadge from '../components/ds/StatusBadge'
import useLoad from '../components/ds/useLoad'
import { tokenStatus } from '../ds/badges'
import { workspaceShellOn } from '../ds/workspaceMode'
import { wsApi } from '../workspaceApi'
import { profileApi } from '../ds/profileApi'
import { applyPreference } from '../ds/profilePrefs'
import { setShowPlanned } from '../ds/capture/planned'
import { usePlannedShown } from '../ds/capture/usePlanned'
import {
  PREF_LABELS, PREF_ORDER, accessRows, failureWords, formatWhen, identityChanged, initials, myRecentActions, passwordFormProblem,
  peoplePath, prefsChanged, ruleRows, shownName,
} from '../ds/profile'

const INPUT = 'bg-gray-900 text-gray-200 rounded border border-white/20 px-2.5 py-2 text-sm w-full min-w-0 max-w-full'
const BTN = 'px-3 py-1.5 rounded text-xs font-semibold bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-50'
const BTN_PLAIN = 'px-3 py-1.5 rounded text-xs bg-white/5 border border-white/10 text-gray-300 hover:bg-white/10 disabled:opacity-50'
const LINK = 'text-xs font-mono text-cyan-300 hover:underline'

const SECTIONS = [['identity', 'Identity'], ['security', 'Security'], ['tokens', 'Access tokens'], ['apikeys', 'API keys'], ['access', 'Access'], ['preferences', 'Preferences']]

function Retry({ onClick }) {
  return <button type="button" className={BTN_PLAIN} onClick={onClick} data-testid="profile-retry">Retry</button>
}

function Section({ id, title, children, hint }) {
  return (
    <section id={`profile-${id}`} data-testid={`profile-${id}`} aria-labelledby={`profile-${id}-h`}
      className="rounded-lg border border-white/10 bg-white/[0.02] p-4 sm:p-5 space-y-4 scroll-mt-4">
      <div>
        <h2 id={`profile-${id}-h`} className="text-sm font-semibold text-white">{title}</h2>
        {hint && <p className="text-xs text-gray-500 mt-0.5">{hint}</p>}
      </div>
      {children}
    </section>
  )
}

function Field({ id, label, hint, children }) {
  return (
    <div className="space-y-1 min-w-0">
      <label htmlFor={id} className="block text-xs text-gray-400">{label}</label>
      {children}
      {hint && <p className="cc-text-meta text-gray-500">{hint}</p>}
    </div>
  )
}

function Avatar({ profile, big }) {
  return (
    <span aria-hidden="true" data-testid="profile-avatar"
      className={`shrink-0 rounded-full bg-cyan-500/20 text-cyan-300 font-bold flex items-center justify-center ${big ? 'w-14 h-14 text-lg' : 'w-8 h-8 text-xs'}`}>
      {initials(profile)}
    </span>
  )
}

function Header({ profile, other }) {
  return (
    <header className="flex items-center gap-4 min-w-0" data-testid="profile-header">
      <Avatar profile={profile} big />
      <div className="min-w-0">
        <h1 className="text-lg font-bold text-white truncate" data-testid="profile-name">{shownName(profile)}</h1>
        <div className="flex flex-wrap items-center gap-2 mt-1">
          <span className="font-mono text-xs text-gray-400">@{profile.username}</span>
          <span className="badge badge-info" data-testid="profile-role">{profile.role}</span>
          {profile.is_admin && <span className="badge badge-warning" data-testid="profile-admin-marker">Administrator</span>}
          {profile.active === false && <span className="badge badge-neutral">Disabled</span>}
          {other && <span className="badge badge-neutral" data-testid="profile-readonly">Read-only view</span>}
        </div>
      </div>
    </header>
  )
}

function Identity({ profile, prefs, onSaved }) {
  const [draft, setDraft] = useState({ display_name: profile.display_name || '', email: profile.email || '' })
  const [state, setState] = useState({ busy: false, error: '', ok: '' })
  const changes = identityChanged(profile, draft)
  const dirty = Object.keys(changes).length > 0
  const save = async () => {
    setState({ busy: true, error: '', ok: '' })
    const r = await profileApi.save(changes).catch(() => null)
    if (r && r.ok) { setState({ busy: false, error: '', ok: 'Saved.' }); onSaved(r.body) } else setState({ busy: false, error: r ? failureWords(r.status, r.body) : 'The server could not be reached.', ok: '' })
  }
  return (
    <Section id="identity" title="Identity" hint="Your username is your sign-in name and cannot be changed here. The display name is what people see.">
      <div className="grid gap-4 sm:grid-cols-2">
        <Field id="pf-username" label="Username"><input id="pf-username" className={`${INPUT} opacity-70`} value={profile.username} readOnly /></Field>
        <Field id="pf-role" label="Role" hint="Set by an administrator or your identity provider."><input id="pf-role" className={`${INPUT} opacity-70`} value={profile.role} readOnly /></Field>
        <Field id="pf-display" label="Display name"><input id="pf-display" className={INPUT} value={draft.display_name} maxLength={64}
          onChange={e => setDraft(d => ({ ...d, display_name: e.target.value }))} data-testid="pf-display-name" /></Field>
        <Field id="pf-email" label="Email" hint="Optional. Used only to identify you to administrators."><input id="pf-email" type="email" className={INPUT} value={draft.email}
          onChange={e => setDraft(d => ({ ...d, email: e.target.value }))} data-testid="pf-email" /></Field>
      </div>
      <dl className="grid gap-x-6 gap-y-1 text-xs sm:grid-cols-2">
        <div className="flex gap-2"><dt className="text-gray-500">Account created</dt><dd className="text-gray-300" data-testid="pf-created">{formatWhen(profile.created_at, prefs) || 'not recorded'}</dd></div>
        <div className="flex gap-2"><dt className="text-gray-500">Last sign-in</dt><dd className="text-gray-300" data-testid="pf-last-login">{formatWhen(profile.last_login, prefs) || 'since the server last started: none yet'}</dd></div>
      </dl>
      {state.error && <Alert tone="error" testid="pf-identity-error">{state.error}</Alert>}
      {state.ok && <p className="text-xs text-emerald-300" role="status" data-testid="pf-identity-ok">{state.ok}</p>}
      <div><button type="button" className={BTN} disabled={!dirty || state.busy} onClick={save} data-testid="pf-identity-save">{state.busy ? 'Saving…' : 'Save identity'}</button></div>
    </Section>
  )
}

function PasswordForm({ profile }) {
  const [f, setF] = useState({ current: '', next: '', confirm: '' })
  const [state, setState] = useState({ busy: false, error: '', ok: '', broken: [] })
  const pw = profile.password || {}
  const rows = ruleRows(pw.rules, state.broken)
  const problem = passwordFormProblem(f)
  const submit = async (e) => {
    e.preventDefault()
    if (problem) { setState(s => ({ ...s, error: problem, ok: '' })); return }
    setState({ busy: true, error: '', ok: '', broken: [] })
    const r = await profileApi.changePassword(f.current, f.next).catch(() => null)
    if (r && r.ok) { setF({ current: '', next: '', confirm: '' }); setState({ busy: false, error: '', ok: 'Password changed. Every other sign-in of this account has ended; this browser stays signed in.', broken: [] }) }
    else setState({ busy: false, ok: '', error: r ? failureWords(r.status, r.body) : 'The server could not be reached.', broken: (r && r.body && r.body.broken) || [] })
  }
  if (!pw.can_change) {
    return <Alert tone="info" testid="pf-password-sso">{pw.reason || 'This account has no local password.'}</Alert>
  }
  return (
    <form onSubmit={submit} className="space-y-3" data-testid="pf-password-form" autoComplete="off">
      <h3 className="text-xs font-semibold text-gray-300">Change password</h3>
      <div className="grid gap-3 sm:grid-cols-3">
        <Field id="pf-cur" label="Current password"><input id="pf-cur" type="password" autoComplete="current-password" className={INPUT} value={f.current}
          onChange={e => setF(x => ({ ...x, current: e.target.value }))} data-testid="pf-current-password" /></Field>
        <Field id="pf-new" label="New password"><input id="pf-new" type="password" autoComplete="new-password" className={INPUT} value={f.next}
          onChange={e => setF(x => ({ ...x, next: e.target.value }))} data-testid="pf-new-password" /></Field>
        <Field id="pf-conf" label="Confirm new password"><input id="pf-conf" type="password" autoComplete="new-password" className={INPUT} value={f.confirm}
          onChange={e => setF(x => ({ ...x, confirm: e.target.value }))} data-testid="pf-confirm-password" /></Field>
      </div>
      <ul className="text-xs space-y-0.5" data-testid="pf-rules" aria-label="Password rules">
        {rows.map(r => (
          <li key={r.id} data-rule={r.id} data-broken={r.broken ? 'true' : 'false'} className={r.broken ? 'text-red-300' : 'text-gray-400'}>
            <span aria-hidden="true">{r.broken ? '✕ ' : '• '}</span>{r.label}{r.broken && <span className="sr-only"> (not met)</span>}
          </li>
        ))}
      </ul>
      {state.error && <Alert tone="error" testid="pf-password-error">{state.error}</Alert>}
      {state.ok && <Alert tone="ok" testid="pf-password-ok">{state.ok}</Alert>}
      <button type="submit" className={BTN} disabled={state.busy} data-testid="pf-password-save">{state.busy ? 'Changing…' : 'Change password'}</button>
    </form>
  )
}

function Security({ profile }) {
  const [ending, setEnding] = useState(false)
  const [msg, setMsg] = useState('')
  const s = profile.sessions || {}
  const m = profile.mfa || {}
  return (
    <Section id="security" title="Security" hint="Your password and your sign-ins.">
      <PasswordForm profile={profile} />
      <div className="border-t border-white/5 pt-4 space-y-2" data-testid="pf-mfa">
        <h3 className="text-xs font-semibold text-gray-300">Two-step sign-in</h3>
        <p className="text-xs text-gray-400">
          {m.enrolled ? 'On: you enter a code from your authenticator app when you sign in.' : 'Off for this account.'}
          {m.required && !m.enrolled ? ' The installation requires it, so you will be asked to set it up at your next sign-in.' : ''}
          {!m.enrolled && !m.required ? ' It is set up on the sign-in screen, and only where the installation requires it.' : ''}
        </p>
      </div>
      <div className="border-t border-white/5 pt-4 space-y-2" data-testid="pf-sessions">
        <h3 className="text-xs font-semibold text-gray-300">Sign-ins</h3>
        <p className="text-xs text-gray-400">{s.note || 'Sign-ins are not stored per device.'}</p>
        {msg && <p className="text-xs text-emerald-300" role="status" data-testid="pf-sessions-ok">{msg}</p>}
        {s.can_end_others && <button type="button" className={BTN_PLAIN} onClick={() => setEnding(true)} data-testid="pf-end-others">End all other sign-ins</button>}
      </div>
      {ending && (
        <ConfirmDialog title="End all other sign-ins" danger confirmLabel="End them"
          body="Every other browser or device signed in as you is signed out. This browser stays signed in."
          onConfirm={async () => { const r = await profileApi.endOthers(); if (!r.ok) throw new Error(failureWords(r.status, r.body)); return r }}
          onClose={out => { setEnding(false); if (out) setMsg('Done. Every other sign-in has ended.') }} />
      )}
    </Section>
  )
}

function TokensSection({ shellOn, workspaces }) {
  const list = useMemo(() => (Array.isArray(workspaces) ? workspaces : []).slice(0, 8), [workspaces])
  const [{ data, loading, error }, reload] = useLoad(
    () => (shellOn ? Promise.all(list.map(w => wsApi.myTokens(w.id).then(t => ({ w, tokens: t }), () => ({ w, tokens: null })))) : Promise.resolve([])),
    [shellOn, list.map(w => w.id).join(',')])
  const now = Date.now()
  return (
    <Section id="tokens" title="Access tokens" hint="Tokens let a tool or agent call the proxy as you. They belong to a workspace; create and revoke them there.">
      {!shellOn && <p className="text-xs text-gray-400" data-testid="pf-tokens-none">This install has no workspaces, so there are no per-workspace tokens to manage here.</p>}
      {shellOn && error && <Alert tone="error" action={<Retry onClick={reload} />}>Your tokens could not be read: {error}</Alert>}
      {shellOn && loading && <p className="text-xs text-gray-500">Loading…</p>}
      {shellOn && !loading && !error && list.length === 0 && <EmptyState testid="pf-tokens-empty" title="You are not in a workspace yet" body="Tokens are issued inside a workspace." />}
      {shellOn && !loading && !error && (data || []).map(({ w, tokens }) => {
        const live = (tokens || []).filter(t => ['active', 'expiring'].includes(tokenStatus(t, now)))
        return (
          <div key={w.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs" data-testid={`pf-tokens-${w.id}`}>
            <span className="text-gray-200 min-w-[8rem]">{w.name || w.id}</span>
            <span className="text-gray-400">{tokens === null ? 'could not be read' : `${live.length} active of ${tokens.length}`}</span>
            {(tokens || []).slice(0, 3).map(t => <span key={t.token_id} className="font-mono text-gray-500">{t.name} <StatusBadge status={tokenStatus(t, now)} /></span>)}
            <Link className={LINK} to={`/w/${encodeURIComponent(w.id)}/settings/tokens`}>Manage tokens</Link>
          </div>
        )
      })}
    </Section>
  )
}

function ApiKeysSection() {
  const [keys, setKeys] = useState(null)
  const [error, setError] = useState('')
  const [name, setName] = useState('')
  const [days, setDays] = useState('90')
  const [busy, setBusy] = useState(false)
  const [fresh, setFresh] = useState(null)   // the key just minted: shown once
  const [revoking, setRevoking] = useState(null)
  const load = async () => {
    try {
      const r = await apiFetch('/api/profile/api-keys')
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      setKeys((await r.json()).keys || [])
      setError('')
    } catch (e) { setError(e.message || 'failed') }
  }
  useEffect(() => { load() }, [])
  const create = async (e) => {
    e.preventDefault()
    if (!name.trim() || busy) return
    setBusy(true)
    try {
      const r = await apiFetch('/api/profile/api-keys', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: name.trim(), expires_days: Number(days) }) })
      const body = await r.json().catch(() => ({}))
      if (!r.ok) throw new Error(body.reason || body.error || `HTTP ${r.status}`)
      setFresh(body.key)
      setName('')
      await load()
    } catch (err) { setError(err.message || 'failed') } finally { setBusy(false) }
  }
  const revoke = async (k) => {
    const r = await apiFetch(`/api/profile/api-keys/${encodeURIComponent(k.id)}`, { method: 'DELETE' })
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    await load()
    return true
  }
  const when = (t) => (t ? new Date(t * 1000).toLocaleDateString() : 'never')
  return (
    <Section id="apikeys" title="API keys" hint="A key lets a script call this dashboard's API as you, with your role. It is shown once; revoke it here at any time. A key cannot create another key.">
      {error && <Alert tone="error" action={<Retry onClick={load} />}>API keys: {error}</Alert>}
      {fresh && (
        <div className="rounded border border-amber-400/30 bg-amber-400/5 p-3 text-xs space-y-1" data-testid="pf-apikey-fresh" role="status">
          <div className="text-amber-200">Copy this key now. It is not shown again.</div>
          <code className="block break-all font-mono text-gray-100" data-testid="pf-apikey-value">{fresh}</code>
          <button type="button" className={BTN_PLAIN} onClick={() => setFresh(null)}>Done</button>
        </div>
      )}
      <form className="flex flex-wrap items-end gap-2" onSubmit={create} data-testid="pf-apikey-form">
        <label className="text-xs text-gray-400 space-y-1">Name
          <input className={INPUT + ' !w-56'} value={name} maxLength={80} onChange={e => setName(e.target.value)} placeholder="ci-bot" />
        </label>
        <label className="text-xs text-gray-400 space-y-1">Expires
          <select className={INPUT + ' !w-36'} value={days} onChange={e => setDays(e.target.value)}>
            <option value="30">in 30 days</option><option value="90">in 90 days</option><option value="365">in a year</option><option value="0">never</option>
          </select>
        </label>
        <button type="submit" className={BTN} disabled={busy || !name.trim()} data-testid="pf-apikey-create">Create key</button>
      </form>
      {keys && keys.length === 0 && <p className="text-xs text-gray-500" data-testid="pf-apikeys-empty">You have no API keys.</p>}
      {keys && keys.length > 0 && (
        <table className="w-full text-xs" data-testid="pf-apikeys-table">
          <thead><tr className="text-left text-gray-500"><th className="font-normal pb-1">Name</th><th className="font-normal pb-1">Created</th><th className="font-normal pb-1">Expires</th><th /></tr></thead>
          <tbody>{keys.map(k => (
            <tr key={k.id} className="border-t border-white/5 text-gray-300" data-testid={`pf-apikey-${k.id}`}>
              <td className="py-1.5">{k.name || '(unnamed)'} <span className="font-mono text-gray-600">aqk_{k.id}…</span></td>
              <td>{when(k.created_at)}</td><td>{when(k.expires_at)}</td>
              <td className="text-right"><button type="button" className={BTN_PLAIN} onClick={() => setRevoking(k)}>Revoke</button></td>
            </tr>))}</tbody>
        </table>
      )}
      {revoking && (
        <ConfirmDialog title={`Revoke the key "${revoking.name || revoking.id}"?`} body="Anything using it stops working at once." confirmLabel="Revoke" danger
          onConfirm={() => revoke(revoking)} onClose={() => setRevoking(null)} />
      )}
    </Section>
  )
}

function AccessSection({ profile, workspaces, shellOn, permissions }) {
  const rows = accessRows({ role: profile.role, workspaces: shellOn ? workspaces : [] })
  const [open, setOpen] = useState(false)
  return (
    <Section id="access" title="Access" hint="Read-only. An administrator changes these.">
      <div className="overflow-x-auto">
        <table className="w-full text-xs" data-testid="pf-access-table">
          <thead><tr className="text-left text-gray-500"><th className="py-1 pr-4 font-normal">Where</th><th className="py-1 pr-4 font-normal">Your role</th><th className="py-1 font-normal">Department</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.key} className="border-t border-white/5" data-testid={`pf-access-${r.key}`}>
                <td className="py-1.5 pr-4 text-gray-200">{r.to ? <Link className="hover:underline" to={r.to}>{r.scope}</Link> : r.scope}</td>
                <td className="py-1.5 pr-4"><span className="badge badge-info">{r.role}</span></td>
                <td className="py-1.5 text-gray-400">{r.department || '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!shellOn && <p className="text-xs text-gray-500">This install has one workspace, so only the organization role applies.</p>}
      <div>
        <button type="button" className={LINK} aria-expanded={open} onClick={() => setOpen(o => !o)} data-testid="pf-permissions-toggle">
          {open ? 'Hide' : 'Show'} what the {profile.role} role can do{Array.isArray(permissions) ? ` (${permissions.length} actions)` : ''}
        </button>
        {open && (Array.isArray(permissions)
          ? <ul className="mt-2 flex flex-wrap gap-1.5" data-testid="pf-permissions">{permissions.map(p => <li key={p} className="font-mono cc-text-meta text-gray-300 bg-white/5 rounded px-1.5 py-0.5">{p}</li>)}</ul>
          : <p className="mt-2 text-xs text-gray-500">The list is not loaded yet.</p>)}
      </div>
      {profile.is_admin && <Link className={LINK} to={peoplePath(shellOn)} data-testid="pf-people-link">Manage people and roles</Link>}
    </Section>
  )
}

function Preferences({ profile, onSaved }) {
  const plannedShown = usePlannedShown()
  const opts = profile.options || {}
  const [draft, setDraft] = useState(profile.preferences || {})
  const [state, setState] = useState({ busy: false, error: '', ok: '' })
  const changes = prefsChanged(profile.preferences, draft)
  const dirty = Object.keys(changes).length > 0
  const save = async () => {
    setState({ busy: true, error: '', ok: '' })
    const r = await profileApi.save({ preferences: changes }).catch(() => null)
    if (r && r.ok) {
      for (const [k, v] of Object.entries(changes)) applyPreference(k, v, { clear: true })  // this browser follows at once
      setState({ busy: false, error: '', ok: 'Saved. They follow you to any browser you sign in on.' })
      onSaved(r.body)
    } else setState({ busy: false, ok: '', error: r ? failureWords(r.status, r.body) : 'The server could not be reached.' })
  }
  const hints = {
    theme: 'Applies to the modern interface. Classic is dark only.',
    ui_mode: 'Modern or Classic. The Classic interface stays available.',
    landing_page: 'Opens when you start the dashboard at its front page.',
    time_zone: 'Used for the times on this page. Other pages show times as your browser does.',
    date_format: 'Used for the dates on this page.',
  }
  return (
    <Section id="preferences" title="Preferences" hint="Kept on your account, so they follow you across browsers.">
      <div className="grid gap-4 sm:grid-cols-2">
        {PREF_ORDER.filter(k => opts[k]).map(k => (
          <Field key={k} id={`pf-${k}`} label={PREF_LABELS[k]} hint={hints[k]}>
            <select id={`pf-${k}`} className={INPUT} value={draft[k] ?? opts[k].default} data-testid={`pf-${k}`}
              onChange={e => setDraft(d => ({ ...d, [k]: e.target.value }))}>
              {opts[k].options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </Field>
        ))}
      </div>
      <label className="flex items-start gap-2 text-xs text-gray-300" htmlFor="pf-show-planned">
        <input id="pf-show-planned" type="checkbox" checked={plannedShown} onChange={e => setShowPlanned(e.target.checked)} data-testid="pf-show-planned" className="mt-0.5" />
        <span>Show planned features<span className="block text-gray-500">Shows buttons, tiles and columns for features that are not built yet, with the reason each is empty. For developers; kept in this browser only, off by default.</span></span>
      </label>
      {state.error && <Alert tone="error">{state.error}</Alert>}
      {state.ok && <p className="text-xs text-emerald-300" role="status" data-testid="pf-prefs-ok">{state.ok}</p>}
      <div><button type="button" className={BTN} disabled={!dirty || state.busy} onClick={save} data-testid="pf-prefs-save">{state.busy ? 'Saving…' : 'Save preferences'}</button></div>
    </Section>
  )
}

function AdminPanel({ profile, shellOn, prefs }) {
  const ctx = useStore(s => s.catalogContext)
  const [{ data, loading, error }, reload] = useLoad(async () => {
    const [v, a] = await Promise.all([
      apiFetch('/api/version', { keepSession: true }).then(r => (r.ok ? r.json() : null)).catch(() => null),
      apiFetch('/api/audit?limit=200', { keepSession: true }).then(r => (r.ok ? r.json() : Promise.reject(new Error(`the audit log answered ${r.status}`)))),
    ])
    return { version: v, audit: a }
  }, [])
  const links = shellOn
    ? [['People', '/account/users'], ['Roles', '/account/roles'], ['Features', '/account/features'], ['Settings', '/account/settings'], ['Audit log', '/account/audit']]
    : [['People', '/admin/users'], ['Settings', '/settings'], ['Audit log', '/admin/audit']]
  const server = data && data.version && data.version.server
  const actions = data ? myRecentActions(data.audit, profile.username) : []
  return (
    <Section id="admin" title="Admin" hint="Only administrators see this panel.">
      <dl className="grid gap-x-6 gap-y-1 text-xs sm:grid-cols-3" data-testid="pf-instance">
        <div className="flex gap-2"><dt className="text-gray-500">Mode</dt><dd className="text-gray-300">{(ctx && ctx.mode) || 'unknown'}</dd></div>
        <div className="flex gap-2"><dt className="text-gray-500">Server</dt><dd className="text-gray-300 font-mono">{(server && server.version) || 'unknown'}</dd></div>
        <div className="flex gap-2"><dt className="text-gray-500">Your role</dt><dd className="text-gray-300">{profile.role}</dd></div>
      </dl>
      <nav aria-label="Admin links" className="flex flex-wrap gap-x-4 gap-y-1" data-testid="pf-admin-links">
        {links.map(([label, to]) => <Link key={to} to={to} className={LINK}>{label}</Link>)}
      </nav>
      <div className="space-y-1" data-testid="pf-admin-actions">
        <h3 className="text-xs font-semibold text-gray-300">Your last actions</h3>
        {loading && <p className="text-xs text-gray-500">Loading…</p>}
        {error && <Alert tone="warn" action={<Retry onClick={reload} />}>The audit log could not be read: {error}</Alert>}
        {!loading && !error && actions.length === 0 && <p className="text-xs text-gray-500">No recorded actions by you in the latest 200 audit rows.</p>}
        {actions.length > 0 && (
          <ul className="text-xs space-y-0.5">
            {actions.map(a => <li key={a.id} className="flex flex-wrap gap-x-3"><span className="text-gray-500 font-mono">{formatWhen(Date.parse(a.timestamp) / 1000, prefs)}</span><span className="font-mono text-gray-200">{a.action}</span><span className="text-gray-400 truncate">{a.resource_id}</span></li>)}
          </ul>
        )}
      </div>
    </Section>
  )
}

function OtherUser({ username, shellOn }) {
  const [{ data, loading, error }, reload] = useLoad(async () => {
    const r = await profileApi.adminView(username)
    if (!r.ok) { const e = new Error(r.status === 404 ? 'There is no such account.' : r.status === 403 ? 'Only administrators can open another account.' : failureWords(r.status, r.body)); e.status = r.status; throw e }
    return r.body
  }, [username])
  if (loading) return <p className="text-xs text-gray-500" data-testid="profile-loading">Loading…</p>
  if (error) return <Alert tone="error" testid="profile-error" action={<Retry onClick={reload} />}>{error}</Alert>
  return (
    <div className="space-y-4" data-testid="profile-other">
      <Header profile={data} other />
      <Section id="identity" title="Account">
        <dl className="grid gap-x-6 gap-y-2 text-xs sm:grid-cols-2">
          <div className="flex gap-2"><dt className="text-gray-500">Display name</dt><dd className="text-gray-200">{data.display_name || '—'}</dd></div>
          <div className="flex gap-2"><dt className="text-gray-500">Email</dt><dd className="text-gray-200">{data.email || '—'}</dd></div>
          <div className="flex gap-2"><dt className="text-gray-500">Status</dt><dd className="text-gray-200">{data.active ? 'Active' : 'Disabled'}</dd></div>
          <div className="flex gap-2"><dt className="text-gray-500">Sign-in</dt><dd className="text-gray-200">{data.sso ? 'Identity provider' : 'Local password'}</dd></div>
          <div className="flex gap-2"><dt className="text-gray-500">Two-step sign-in</dt><dd className="text-gray-200">{data.mfa && data.mfa.enrolled ? 'On' : 'Off'}</dd></div>
          <div className="flex gap-2"><dt className="text-gray-500">Created</dt><dd className="text-gray-200">{formatWhen(data.created_at) || 'not recorded'}</dd></div>
        </dl>
        <p className="text-xs text-gray-500">This view is read-only. Reset a password, disable the account or change the role in People.</p>
        <Link className={LINK} to={peoplePath(shellOn)} data-testid="pf-open-people">Open People</Link>
      </Section>
    </div>
  )
}

export default function ProfilePage() {
  const { username } = useParams()
  const me = useStore(s => s.user)
  const ctx = useStore(s => s.catalogContext)
  const workspaces = useStore(s => s.workspaces)
  const permissions = useStore(s => s.permissions)
  const shellOn = workspaceShellOn(ctx)
  const [{ data, loading, error }, reload] = useLoad(async () => {
    const r = await profileApi.get()
    if (!r.ok) { const e = new Error(failureWords(r.status, r.body)); e.status = r.status; throw e }
    return r.body
  }, [])
  const [saved, setSaved] = useState(null)
  useEffect(() => { if (data) setSaved(data) }, [data])
  const profile = saved || data
  if (username && me && username !== me.username) return <div className="space-y-4 max-w-4xl" data-testid="profile-page"><OtherUser username={username} shellOn={shellOn} /></div>
  if (loading && !profile) return <p className="text-xs text-gray-500" data-testid="profile-loading">Loading your profile…</p>
  if (error && !profile) {
    return <Alert tone="error" testid="profile-error" action={<Retry onClick={reload} />}>{error}</Alert>
  }
  if (!profile) return null
  const prefs = profile.preferences || {}
  const onSaved = (body) => { if (body) setSaved(body) }
  return (
    <div className="space-y-4 max-w-4xl" data-testid="profile-page">
      <Header profile={profile} />
      <nav aria-label="On this page" className="flex flex-wrap gap-x-4 gap-y-1" data-testid="profile-toc">
        {[...SECTIONS, ...(profile.is_admin ? [['admin', 'Admin']] : [])].map(([id, label]) => (
          <button key={id} type="button" className={LINK}
            onClick={() => { const el = document.getElementById(`profile-${id}`); if (el && el.scrollIntoView) el.scrollIntoView({ behavior: 'smooth', block: 'start' }) }}>{label}</button>
        ))}
      </nav>
      <Identity profile={profile} prefs={prefs} onSaved={onSaved} />
      <Security profile={profile} />
      <TokensSection shellOn={shellOn} workspaces={workspaces} />
      <ApiKeysSection />
      <AccessSection profile={profile} workspaces={workspaces} shellOn={shellOn} permissions={permissions} />
      <Preferences profile={profile} onSaved={onSaved} />
      {profile.is_admin && <AdminPanel profile={profile} shellOn={shellOn} prefs={prefs} />}
    </div>
  )
}
