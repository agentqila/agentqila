import React, { useEffect, useState } from 'react'
import { jget, jsend } from './judgesApi'
import { BTN_MAIN, ChipInput, CheckGroup, ErrorList, Field, INPUT, Select } from './JudgesShared'
import { errorLines } from './judgesLogic'
import { configOptions, policyBody, policyForm, policySummary } from './judgesConfigLogic'

// Judge policy: what an organization or a workspace allows. An organization's values are ceilings; a workspace can only tighten
// them (Rust merges). Choosing which models and providers a judge may use, caps, locks and approval are fixed-set controls.

export default function JudgePolicyPanel({ schema, send = jsend }) {
  const [data, setData] = useState(null)
  const [scope, setScope] = useState('workspace')
  const [form, setForm] = useState(policyForm(null))
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const [saved, setSaved] = useState(false)
  const load = () => jget('/api/judge-policy').then((d) => { setData(d); setForm(policyForm(((scope === 'org' ? d.org : d.workspace) || {}).policy)) }).catch(() => setData({ error: true }))
  useEffect(() => { load() }, []) // eslint-disable-line react-hooks/exhaustive-deps
  if (!data) return null
  if (data.error) return null
  const you = data.you || {}
  const o = configOptions(schema)
  const set = (k) => (v) => { setSaved(false); setForm({ ...form, [k]: v }) }
  const pickScope = (s) => { setScope(s); setForm(policyForm(((s === 'org' ? data.org : data.workspace) || {}).policy)) }
  const providers = ((data.schema && data.schema.providers) || ['anthropic']).map((p) => ({ value: p, label: p }))
  const models = (data.models || []).map((m) => ({ value: m.model, label: m.model }))
  const save = async () => {
    setBusy(true); setErrs([]); setSaved(false)
    const row = scope === 'org' ? data.org : data.workspace
    const r = await send('PUT', '/api/judge-policy', { scope, policy: policyBody(form), rev: row ? row.rev : undefined })
    setBusy(false)
    if (r.ok) { setSaved(true); load() } else setErrs(errorLines(r.data))
  }
  const num = (k, label, hint) => (
    <Field label={label} htmlFor={`pol-${k}`} hint={hint}><input id={`pol-${k}`} type="number" min="0" step="any" className={`${INPUT} w-28`} value={form[k]} disabled={!you.can_approve} onChange={(e) => set(k)(e.target.value)} /></Field>
  )
  return (
    <details className="glass-card p-3" data-testid="judge-policy">
      <summary className="cursor-pointer text-xs font-semibold text-gray-200">Judge policy</summary>
      <div className="mt-2 space-y-3">
        <p className="text-xs text-gray-400" data-testid="judge-policy-summary">{policySummary(data.effective)}</p>
        {you.can_approve ? (
          <Field label="Edit the policy of" htmlFor="pol-scope" hint="The organization policy is set by an org admin; a workspace can only tighten it.">
            <Select id="pol-scope" value={scope} rows={[{ value: 'workspace', label: 'this workspace' }, ...(you.org_admin ? [{ value: 'org', label: 'the organization' }] : [])]} onChange={pickScope} />
          </Field>
        ) : <p className="cc-text-meta text-gray-500">You can read the policy. Changing it needs the judges.approve permission.</p>}
        <label className="inline-flex items-center gap-1 text-xs text-gray-200 font-mono"><input type="checkbox" checked={form.require_approval} disabled={!you.can_approve} onChange={(e) => set('require_approval')(e.target.checked)} />every judge needs a review and an approval</label>
        <CheckGroup id="pol-providers" legend="Providers a judge may use (none ticked: any)" rows={providers} value={form.allowed_providers} onChange={set('allowed_providers')} disabled={!you.can_approve} />
        <CheckGroup id="pol-models" legend="Models a judge may use (none ticked: any priced model)" rows={models} value={form.allowed_models} onChange={set('allowed_models')} disabled={!you.can_approve} />
        <label className="inline-flex items-center gap-1 text-xs text-gray-200 font-mono"><input type="checkbox" checked={form.webhooks_allowed} disabled={!you.can_approve} onChange={(e) => set('webhooks_allowed')(e.target.checked)} />webhook judges are allowed</label>
        <ChipInput id="pol-hosts" label="Webhook hosts allowed (empty: any public host)" value={form.webhook_hosts} onChange={set('webhook_hosts')} disabled={!you.can_approve} placeholder="hooks.example.com" />
        <ChipInput id="pol-locked" label="Judges workspaces may not override (slugs)" value={form.locked_slugs} onChange={set('locked_slugs')} disabled={!you.can_approve || scope !== 'org'} placeholder="a slug, press Enter" />
        <ChipInput id="pol-usable" label="Inherited judges this workspace may use (empty: all)" value={form.usable_slugs} onChange={set('usable_slugs')} disabled={!you.can_approve || scope !== 'workspace'} placeholder="a slug, press Enter" />
        <Field label="Keep with each result, at most" htmlFor="pol-storage"><Select id="pol-storage" value={form.result_storage} rows={o.storage} onChange={set('result_storage')} disabled={!you.can_approve} blank="no limit" /></Field>
        <div className="flex flex-wrap gap-4">
          {scope === 'org' ? num('org_daily_cap_usd', 'Organization cap, USD a day') : null}
          {num('workspace_daily_cap_usd', 'Workspace cap, USD a day', 'Never above the instance cap.')}
          {num('per_judge_cap_max_usd', 'Highest cap one judge may set')}
          {num('rate_limit_per_min', 'Calls per minute, per judge')}
        </div>
        <ErrorList lines={errs} testid="judge-policy-errors" />
        {you.can_approve ? <button type="button" className={BTN_MAIN} disabled={busy} onClick={save} data-testid="judge-policy-save">Save policy</button> : null}
        {saved ? <p className="text-xs text-green-400" role="status">Policy saved.</p> : null}
      </div>
    </details>
  )
}
