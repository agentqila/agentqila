import { useEffect, useState } from 'react'
import useLoad from '../../components/ds/useLoad'
import { validateFields } from '../../ds/forms'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import Settings from '../Settings'
import { AccountGate, PageHeader } from './common'
import DelegationsPanel from '../../components/ds/DelegationsPanel'
import { delegationApi } from '../../workspaceApi'
import Alert from '../../components/ds/Alert'
import OrgNameField from '../../components/ds/OrgNameField'
import SetupStory from './setup/SetupStory'

export const FIELDS = [
  { name: 'proxy_public_url', label: 'Proxy public URL', type: 'text', required: true,
    help: 'The address clients use; it fills the token snippets.',
    validate: v => (/^https?:\/\/\S+$/.test(String(v).trim()) ? null : 'Enter an http or https URL') },
  { name: 'unattributed_requests', label: 'Requests without a token', type: 'select',
    options: [{ value: 'refuse', label: 'refuse' }, { value: 'flag', label: 'flag (charge to the default workspace)' }] },
  { name: 'allow_client_provider_keys', label: 'Client provider keys', type: 'checkbox',
    help: 'Allow a client to send its own provider key instead of the proxy’s.' },
  { name: 'token_default_days', label: 'Token lifetime default (days)', type: 'number', required: true, min: 1, max: 3650 },
  { name: 'token_max_days', label: 'Token lifetime max (days)', type: 'number', required: true, min: 1, max: 3650,
    validate: (v, all) => (Number(all.token_default_days) > Number(v) ? 'The default must not exceed the max' : null) },
]

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'

/** The control of one organization field (FIELDS entry): a dropdown, a switch or a text / number box. onChange gets the new value. */
export function OrgFieldControl({ f, value, onChange, id = `os-${f.name}`, disabled = false }) {
  if (f.type === 'select') return (
    <select id={id} className={INPUT} value={value} disabled={disabled} onChange={e => onChange(e.target.value)}>
      {f.options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
    </select>
  )
  if (f.type === 'checkbox') return <input id={id} type="checkbox" className="mt-2" checked={!!value} disabled={disabled} onChange={e => onChange(e.target.checked)} />
  return <input id={id} className={INPUT} type={f.type === 'number' ? 'number' : 'text'} value={value} disabled={disabled} onChange={e => onChange(e.target.value)} />
}

function OrgSettings() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.settings(), [])
  const [values, setValues] = useState(null)
  const [errors, setErrors] = useState({})
  const [msg, setMsg] = useState('')
  const [saveError, setSaveError] = useState('')
  useEffect(() => { if (data) setValues(Object.fromEntries(FIELDS.map(f => [f.name, data[f.name] ?? '']))) }, [data])
  const save = e => {
    e.preventDefault()
    const errs = validateFields(FIELDS, values)
    setErrors(errs)
    if (Object.keys(errs).length) return
    const changes = {}
    for (const f of FIELDS) {
      let v = values[f.name]
      if (f.type === 'number') v = Number(v)
      if (f.type === 'text') v = String(v).trim()
      if (v !== data[f.name]) changes[f.name] = v
    }
    if (!Object.keys(changes).length) { setMsg('Nothing changed'); return }
    setSaveError('')
    accountApi.putSettings(changes).then(() => { setMsg('Saved'); reload() })
      .catch(err => { if (!isScopeChange(err)) setSaveError(err.message) })
  }
  if (error) return <Alert>{error}</Alert>
  if (loading && !values) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!values) return null
  return (
    <form onSubmit={save} className="max-w-2xl space-y-3 rounded-lg border border-white/5 p-4" data-testid="org-settings" noValidate>
      {FIELDS.map(f => (
        <div key={f.name} className="grid grid-cols-[14rem_1fr] gap-3 items-start">
          <label htmlFor={`os-${f.name}`} className="text-xs text-gray-400 pt-1.5">{f.label}</label>
          <div>
            <OrgFieldControl f={f} value={values[f.name]} onChange={x => setValues(v => ({ ...v, [f.name]: x }))} />
            {f.help && <div className="mt-1 text-[11px] text-gray-600">{f.help}</div>}
            {errors[f.name] && <div className="mt-1 text-[11px] text-red-300">{errors[f.name]}</div>}
          </div>
        </div>
      ))}
      {saveError && <Alert>{saveError}</Alert>}
      <div className="flex items-center gap-3">
        <button type="submit" className={BTN}>Save</button>
        {msg && <span className="text-xs text-emerald-300" role="status">{msg}</span>}
        {data && data.updated_at && <span className="text-[11px] text-gray-600">Last changed {String(data.updated_at).slice(0, 16).replace('T', ' ')}{data.updated_by ? ` by ${data.updated_by}` : ''}</span>}
      </div>
    </form>
  )
}

// The settings page: the story (ordered chapters, see setup/SetupStory.jsx). The old stack stays as AllSettings (routed by Task 5).
export default function AccountSettings() {
  return (
    <AccountGate>
      <SetupStory />
    </AccountGate>
  )
}

// Organization settings (cc_org_settings) and, below, the org-level proxy configuration page of R1 (spec 7.4: the
// existing /settings page stays org-level and is reached from the Admin console).
export function AllSettings() {
  return (
    <AccountGate>
      <div className="space-y-6" data-testid="account-settings">
        <PageHeader title="Organization settings" />
        <OrgNameField />
        <OrgSettings />
        <DelegationsPanel title="Auditors" testid="org-auditors" scopeKind="org" scopeId="org_default" list={delegationApi.org}
          base="/api/account/delegations" />
        <section className="space-y-3" data-testid="proxy-configuration">
          <h2 className="text-sm font-bold text-gray-200">Proxy configuration</h2>
          <Settings readiness={false} />
        </section>
      </div>
    </AccountGate>
  )
}
