import { useEffect, useState } from 'react'
import useLoad from '../../components/ds/useLoad'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import InfoTip from '../../components/ds/InfoTip'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { capStatus, configChanges, headline, levelRoles, mappingRow, planSections, roleLabel, runRows, statusChip } from '../../ds/automaticIdentity'

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const SECTION = 'rounded-lg border border-white/5 p-4 space-y-3'
const CHIP = { neutral: 'border-white/15 text-gray-300', ok: 'border-emerald-500/40 text-emerald-200', warn: 'border-amber-500/40 text-amber-200', bad: 'border-red-500/40 text-red-200' }

// A failed call is shown in words; a workspace or scope change is not an error.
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

function Field({ id, label, help, children }) {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-[14rem_1fr] gap-1 sm:gap-3 items-start">
      <label htmlFor={id} className="text-xs text-gray-400 pt-1.5">{label}</label>
      <div>{children}{help && <div className="mt-1 cc-text-label text-gray-500">{help}</div>}</div>
    </div>
  )
}

const Select = ({ id, value, onChange, options, placeholder, disabled }) => (
  <select id={id} className={INPUT} value={value} disabled={disabled} onChange={e => onChange(e.target.value)}>
    {placeholder && <option value="">{placeholder}</option>}
    {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
  </select>
)

const FORM_KEYS = ['provider', 'tenant_id', 'client_id', 'client_secret_ref', 'scope', 'ceiling', 'allow_org_admin', 'adopt_existing',
  'max_remove_pct', 'max_remove_count', 'schedule_enabled', 'interval_s', 'jit_enabled']

function ConnectionPanel({ cfg, schema, hint, reload }) {
  const [form, setForm] = useState(null)
  const [steps, setSteps] = useState(null)
  const [testing, setTesting] = useState(false)
  const a = useAction()
  useEffect(() => { setForm(Object.fromEntries(FORM_KEYS.map(k => [k, cfg[k]]))) }, [cfg])
  if (!form) return null
  const set = (k, v) => setForm(f => ({ ...f, [k]: v }))
  const save = e => {
    e.preventDefault()
    const body = { ...form, max_remove_pct: Number(form.max_remove_pct), max_remove_count: Number(form.max_remove_count), interval_s: Number(form.interval_s) }
    const changes = configChanges(body, cfg)
    if (!Object.keys(changes).length) { a.run(async () => ({}), 'Nothing changed'); return }
    a.run(() => accountApi.autoIdentityPutConfig(changes), 'Saved').then(out => { if (out) reload() })
  }
  const test = async () => {
    setTesting(true); setSteps(null)
    const out = await a.run(() => accountApi.autoIdentityTest(), '')
    setTesting(false)
    if (out) setSteps(out)
  }
  return (
    <form onSubmit={save} className={SECTION} data-testid="auto-identity-connection" noValidate>
      <h2 className="text-sm font-bold text-gray-200">Connection</h2>
      <Alert tone="info" testid="auto-identity-honest">
        One-time setup in Microsoft Entra ID: register an application and grant it the application permissions <b>User.Read.All</b>, <b>Group.Read.All</b> and <b>GroupMember.Read.All</b> (admin consent). The server reads the directory; nothing is ever written back to it. The SCIM route stays available and coexists: people made through SCIM are not touched by this sync unless you adopt them.
      </Alert>
      <Field id="ai-provider" label="Provider">
        <Select id="ai-provider" value={form.provider} onChange={v => set('provider', v)}
          options={schema.providers.map(p => ({ value: p.id, label: p.available ? p.label : `${p.label} (coming)` }))} />
        <div className="mt-1 cc-text-label text-gray-500">Only Microsoft Entra ID is available now; Okta and Google Workspace are coming.</div>
      </Field>
      <Field id="ai-tenant" label="Directory (tenant) id"><input id="ai-tenant" className={INPUT} value={form.tenant_id} autoComplete="off" onChange={e => set('tenant_id', e.target.value)} /></Field>
      <Field id="ai-client" label="Application (client) id"><input id="ai-client" className={INPUT} value={form.client_id} autoComplete="off" onChange={e => set('client_id', e.target.value)} /></Field>
      <Field id="ai-secret" label="Client secret reference" help={<>Where the server reads the secret: {hint}. The secret itself is never entered here.{cfg.client_secret_ref && !cfg.secret_resolves ? ' This reference does not resolve to a secret on the server right now.' : ''}</>}>
        <input id="ai-secret" className={INPUT} value={form.client_secret_ref} autoComplete="off" onChange={e => set('client_secret_ref', e.target.value)} />
      </Field>
      <Field id="ai-scope" label="Who is synced">
        <Select id="ai-scope" value={form.scope} onChange={v => set('scope', v)} options={schema.scopes.map(s => ({ value: s.id, label: s.label }))} />
      </Field>
      <Field id="ai-ceiling" label="Highest role sync may give" help="Mappings above this are lowered to it and the preview says so.">
        <Select id="ai-ceiling" value={form.ceiling} onChange={v => set('ceiling', v)} options={schema.ceilings.map(s => ({ value: s.id, label: s.label }))} />
      </Field>
      <Field id="ai-orgadmin" label="Org admin by group">
        <label className="text-xs text-gray-300"><input id="ai-orgadmin" type="checkbox" checked={form.allow_org_admin} onChange={e => set('allow_org_admin', e.target.checked)} /> allow a mapping to give the organization admin role</label>
        <div className="mt-1 cc-text-label text-gray-500">Off: an admin mapping at organization level gives operator. It also needs the ceiling above set to Admin.</div>
      </Field>
      <Field id="ai-adopt" label="Existing accounts">
        <label className="text-xs text-gray-300"><input id="ai-adopt" type="checkbox" checked={form.adopt_existing} onChange={e => set('adopt_existing', e.target.checked)} /> adopt accounts that match a directory person</label>
        <div className="mt-1 cc-text-label text-gray-500">Off: accounts made through SCIM, sign-in or by hand are left alone.</div>
      </Field>
      <Field id="ai-pct" label="Safety limit" help="A sync that would remove more people than this waits for your confirmation.">
        <div className="flex items-center gap-2 text-xs text-gray-300">
          <input id="ai-pct" type="number" min="0" max="100" aria-label="Percent of synced people" className={INPUT + ' max-w-[5rem]'} value={form.max_remove_pct} onChange={e => set('max_remove_pct', e.target.value)} /> percent or
          <input type="number" min="0" max="100000" aria-label="Number of people" className={INPUT + ' max-w-[6rem]'} value={form.max_remove_count} onChange={e => set('max_remove_count', e.target.value)} /> people
        </div>
      </Field>
      <Field id="ai-jit" label="At sign-in">
        <label className="text-xs text-gray-300"><input id="ai-jit" type="checkbox" checked={form.jit_enabled} onChange={e => set('jit_enabled', e.target.checked)} /> apply the mappings when someone signs in with SSO</label>
        <div className="mt-1 cc-text-label text-gray-500">Uses the groups in the sign-in token (or looks them up when the token has too many). Accounts SCIM made are never claimed.</div>
      </Field>
      <Field id="ai-schedule" label="Schedule">
        <label className="text-xs text-gray-300"><input id="ai-schedule" type="checkbox" checked={form.schedule_enabled} onChange={e => set('schedule_enabled', e.target.checked)} /> sync on a schedule</label>
        <span className="ml-3 text-xs text-gray-300">every <input type="number" min="300" aria-label="Seconds between syncs" className={INPUT + ' inline-block max-w-[6rem]'} value={form.interval_s} onChange={e => set('interval_s', e.target.value)} /> seconds</span>
        <div className="mt-1 cc-text-label text-gray-500">Also needs the server setting <span className="font-mono">CC_IDENTITY_SYNC=on</span> (off by default).</div>
      </Field>
      <Notes a={a} />
      {steps && (
        <ol className="text-xs space-y-1" data-testid="auto-identity-steps" aria-label="Connection test steps">
          {steps.steps.map(s => (
            <li key={s.step} className={s.ok ? 'text-emerald-300' : 'text-red-300'}>{s.ok ? 'OK' : 'Failed'}: {s.step}{s.message ? ` - ${s.message}` : s.error ? ` (${s.error})` : ''}</li>
          ))}
          <li className={steps.ok ? 'text-emerald-300' : 'text-amber-200'} role="status">{steps.ok ? 'The directory can be read.' : 'The directory could not be read yet.'}</li>
        </ol>
      )}
      <div className="flex items-center gap-3">
        <button type="submit" className={BTN}>Save</button>
        <button type="button" className={BTN} disabled={testing} onClick={test}>{testing ? 'Testing…' : 'Test connection'}</button>
      </div>
    </form>
  )
}

function MappingsPanel({ schema, mappings, workspaces, departments, configured, reload }) {
  const [groups, setGroups] = useState(null)
  const [loadingGroups, setLoadingGroups] = useState(false)
  const [m, setM] = useState({ group_id: '', level: 'workspace', target_id: '', role: 'viewer' })
  const a = useAction()
  const names = { workspace: Object.fromEntries(workspaces.map(w => [w.id, w.name])), department: Object.fromEntries(departments.map(d => [d.id || d.department_id, d.name])) }
  const targets = m.level === 'workspace' ? workspaces.map(w => ({ value: w.id, label: w.name })) : m.level === 'department' ? departments.map(d => ({ value: d.id || d.department_id, label: d.name })) : []
  const roles = levelRoles(schema, m.level)
  const loadGroups = async () => {
    setLoadingGroups(true)
    const out = await a.run(() => accountApi.autoIdentityGroups(''), '')
    setLoadingGroups(false)
    if (out && out.error) a.run(async () => { throw new Error(out.message || out.error) }, '')
    else if (out) setGroups(out.groups)
  }
  const ready = m.group_id && roles.includes(m.role) && (m.level === 'org' || m.target_id)
  const groupName = id => ((groups || []).find(g => g.id === id) || {}).display_name || ''
  const add = e => {
    e.preventDefault()
    a.run(() => accountApi.autoIdentityPutMapping({ ...m, group_name: groupName(m.group_id) }), 'Mapping saved').then(o => { if (o) { setM(x => ({ ...x, group_id: '' })); reload() } })
  }
  const [removing, setRemoving] = useState(null)
  return (
    <section className={SECTION} data-testid="auto-identity-mappings">
      <h2 className="text-sm font-bold text-gray-200">Group mapping <InfoTip label="How mappings work">A person in a directory group, directly or through nested groups, gets the role at the level you choose. The highest role wins; the ceiling above caps it. Removing a mapping removes only the access it gave.</InfoTip></h2>
      {mappings.length === 0
        ? <p className="text-xs text-gray-500" data-testid="auto-identity-no-mappings">No mappings yet. With "members of mapped groups only", nobody is synced until a group is mapped.</p>
        : (
          <table className="w-full text-xs">
            <caption className="sr-only">Directory groups and the access they give</caption>
            <thead><tr className="text-left text-gray-500"><th scope="col" className="font-normal py-1">Directory group</th><th scope="col" className="font-normal">Level</th><th scope="col" className="font-normal">Where</th><th scope="col" className="font-normal">Role</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
            <tbody>
              {mappings.map(x => { const r = mappingRow(x, schema, names); return (
                <tr key={r.id} className="border-t border-white/5"><td className="py-1 text-gray-200">{r.group}</td><td className="text-gray-400">{r.level}</td><td className="text-gray-400">{r.target}</td><td className="text-gray-300">{r.role}</td>
                  <td className="text-right"><button type="button" className="cc-text-label font-mono text-red-300" onClick={() => setRemoving(x)} aria-label={`Remove mapping for ${r.group}`}>Remove</button></td></tr>) })}
            </tbody>
          </table>
        )}
      <form onSubmit={add} className="grid grid-cols-1 sm:grid-cols-2 gap-2">
        <div>
          <label htmlFor="am-group" className="block cc-text-label text-gray-500 mb-1">Directory group</label>
          {groups
            ? <Select id="am-group" value={m.group_id} onChange={v => setM(x => ({ ...x, group_id: v }))} placeholder="Choose a group…" options={groups.map(g => ({ value: g.id, label: g.display_name || g.id }))} />
            : <input id="am-group" className={INPUT} value={m.group_id} placeholder="group id (or load the list)" aria-describedby="am-group-help" onChange={e => setM(x => ({ ...x, group_id: e.target.value.trim() }))} />}
          <div id="am-group-help" className="mt-1 cc-text-label text-gray-500">
            <button type="button" className="underline" disabled={!configured || loadingGroups} onClick={loadGroups}>{loadingGroups ? 'Loading…' : groups ? 'Reload groups from the directory' : 'Load groups from the directory'}</button>
            {!configured && ' (fill in the connection first)'}
          </div>
        </div>
        <div>
          <label htmlFor="am-level" className="block cc-text-label text-gray-500 mb-1">Level</label>
          <Select id="am-level" value={m.level} onChange={v => setM(x => ({ ...x, level: v, target_id: '', role: levelRoles(schema, v).includes(x.role) ? x.role : 'viewer' }))}
            options={schema.levels.map(l => ({ value: l.id, label: l.label }))} />
        </div>
        <div>
          <label htmlFor="am-target" className="block cc-text-label text-gray-500 mb-1">{m.level === 'department' ? 'Department' : 'Workspace'}</label>
          <Select id="am-target" value={m.target_id} disabled={m.level === 'org'} onChange={v => setM(x => ({ ...x, target_id: v }))} placeholder={m.level === 'org' ? 'Whole organization' : 'Choose…'} options={targets} />
        </div>
        <div>
          <label htmlFor="am-role" className="block cc-text-label text-gray-500 mb-1">Role</label>
          <Select id="am-role" value={m.role} onChange={v => setM(x => ({ ...x, role: v }))} options={roles.map(r => ({ value: r, label: roleLabel(schema, m.level, r) }))} />
        </div>
        <div className="sm:col-span-2"><button type="submit" className={BTN} disabled={!ready}>Save mapping</button></div>
      </form>
      <Notes a={a} />
      {removing && (
        <ConfirmDialog title="Remove mapping" danger confirmLabel="Remove" body="Access this mapping gave is taken away at the next sync."
          onConfirm={() => accountApi.autoIdentityDeleteMapping(removing.mapping_id)}
          onClose={out => { setRemoving(null); if (out) { a.run(async () => out, 'Mapping removed'); reload() } }} />
      )}
    </section>
  )
}

function PreviewPanel({ configured, onApplied }) {
  const [plan, setPlan] = useState(null)
  const [busy, setBusy] = useState('')
  const [confirm, setConfirm] = useState(false)
  const [result, setResult] = useState(null)
  const a = useAction()
  const cap = capStatus(plan && plan.cap)
  const preview = async () => {
    setBusy('preview'); setResult(null)
    const out = await a.run(() => accountApi.autoIdentityPreview(), '')
    setBusy('')
    if (out && out.plan) setPlan(out.plan)
    else if (out) { setPlan(null); setResult({ tone: 'error', text: out.message || out.error || 'The directory could not be read' }) }
  }
  const apply = async (yes) => {
    setBusy('apply')
    const out = await a.run(() => accountApi.autoIdentityApply(yes), '')
    setBusy('')
    if (!out) return
    if (out.plan) setPlan(out.plan)
    if (out.applied) { setResult({ tone: 'ok', text: `Applied. ${headline(out.plan.summary)}.${out.issues && out.issues.length ? ` ${out.issues.length} line(s) could not be applied and were reported.` : ''}` }); onApplied() }
    else setResult({ tone: out.error === 'cap_exceeded' ? 'warn' : 'error', text: out.message || out.error || 'Nothing was applied' })
  }
  return (
    <section className={SECTION} data-testid="auto-identity-preview">
      <h2 className="text-sm font-bold text-gray-200">Preview and apply</h2>
      <p className="text-xs text-gray-400">Preview reads the directory and shows what would change. Nothing is written until you apply.</p>
      <div className="flex gap-3">
        <button type="button" className={BTN} disabled={!configured || !!busy} onClick={preview}>{busy === 'preview' ? 'Reading the directory…' : 'Preview'}</button>
        <button type="button" className={BTN} disabled={!plan || !!busy || !plan.applyable && !cap.needsConfirm} onClick={() => (cap.needsConfirm ? setConfirm(true) : apply(false))}>{busy === 'apply' ? 'Applying…' : 'Apply'}</button>
      </div>
      {!configured && <p className="text-xs text-gray-500">Fill in the connection above to preview.</p>}
      <Notes a={a} />
      {result && <Alert tone={result.tone} testid="auto-identity-result">{result.text}</Alert>}
      {plan && (
        <div className="space-y-2" data-testid="auto-identity-plan">
          <p className="text-sm text-gray-100" role="status">{headline(plan.summary)}</p>
          <Alert tone={cap.tone === 'ok' ? 'ok' : cap.tone === 'warn' ? 'warn' : 'error'} testid="auto-identity-cap">{cap.text}</Alert>
          {planSections(plan).map(s => (
            <details key={s.key} className="rounded border border-white/5 px-3 py-2" data-testid={'plan-' + s.key}>
              <summary className="cursor-pointer text-xs text-gray-200">{s.title} ({s.rows.length})</summary>
              <ul className="mt-2 text-xs text-gray-400 space-y-0.5 max-h-64 overflow-auto">{s.rows.map((r, i) => <li key={i}>{r}</li>)}</ul>
            </details>
          ))}
          {plan.truncated && Object.keys(plan.truncated).length > 0 && <p className="cc-text-label text-gray-500">Long lists are cut at 500 lines here; the counts above are complete.</p>}
        </div>
      )}
      {confirm && (
        <ConfirmDialog title="Apply a sync over the safety limit" danger confirmLabel="Apply anyway"
          body={<>{cap.text} People who are removed lose access at once and their tokens are revoked. Apply only if you expect this.</>}
          onConfirm={() => accountApi.autoIdentityApply(true)}
          onClose={out => { setConfirm(false); if (out) { if (out.plan) setPlan(out.plan); setResult(out.applied ? { tone: 'ok', text: `Applied. ${headline((out.plan || {}).summary)}.` } : { tone: 'error', text: out.message || out.error }); if (out.applied) onApplied() } }} />
      )}
    </section>
  )
}

function HistoryPanel({ runs }) {
  const rows = runRows(runs)
  return (
    <section className={SECTION} data-testid="auto-identity-history">
      <h2 className="text-sm font-bold text-gray-200">Sync history</h2>
      {rows.length === 0 ? <p className="text-xs text-gray-500">No syncs yet.</p> : (
        <table className="w-full text-xs">
          <caption className="sr-only">Recent syncs</caption>
          <thead><tr className="text-left text-gray-500"><th scope="col" className="font-normal py-1">When</th><th scope="col" className="font-normal">What</th><th scope="col" className="font-normal">How</th><th scope="col" className="font-normal">Result</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.id} className="border-t border-white/5 align-top">
                <td className="py-1 text-gray-400 font-mono">{r.when}</td><td className="text-gray-300">{r.mode}</td><td className="text-gray-500">{r.trigger}</td>
                <td className={r.outcome === 'ok' ? 'text-gray-300' : 'text-amber-200'}>{r.outcome === 'ok' ? r.summary : `${r.outcome}${r.error ? ': ' + r.error : ''}`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}

export default function AutomaticIdentity() {
  const [{ data, loading, error }, reload] = useLoad(() => Promise.all([
    accountApi.autoIdentityConfig(), accountApi.autoIdentityMappings(), accountApi.autoIdentityRuns(),
    accountApi.workspaces().catch(() => []), accountApi.departments().catch(() => []),
  ]), [])
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <div className="text-xs text-cyan-400 font-mono animate-pulse" role="status">Loading…</div>
  if (!data) return null
  const [conf, mappings, runs, workspaces, departments] = data
  const chip = statusChip(runs.state, conf.config)
  return (
    <div className="space-y-4" data-testid="auto-identity">
      <div className="flex items-center justify-between gap-3">
        <p className="text-xs text-gray-400">People, groups (nested ones too) and service principals from your directory appear here without a SCIM connector.</p>
        <span className={'shrink-0 rounded-full border px-2 py-0.5 cc-text-label font-mono ' + CHIP[chip.tone]} data-testid="auto-identity-chip" role="status">{chip.text}</span>
      </div>
      <ConnectionPanel cfg={conf.config} schema={conf.schema} hint={conf.secret_hint} reload={reload} />
      <MappingsPanel schema={conf.schema} mappings={mappings} workspaces={workspaces} departments={departments} configured={conf.config.configured} reload={reload} />
      <PreviewPanel configured={conf.config.configured} onApplied={reload} />
      <HistoryPanel runs={runs.runs} />
    </div>
  )
}
