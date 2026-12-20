import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { orgTreeApi } from '../../workspaceApi'
import { useStore } from '../../store'
import Alert from './Alert'
import { StatusChip, Tile } from './OrgTreePanels'
import { HereChip } from './OrgTreeSettings'
import { ORG_DEFAULT_LABEL, orgNameProblem, orgNamed, usd } from '../../ds/orgTree'

// The Overview of a selected agent or workflow (what it is, when it was seen, how much it ran and cost, the tools it may use), and the
// organization's name editor. Agents appear in the tree by themselves from their first run; nothing here registers anything.

const fmtTime = (v) => (v ? String(v).replace('T', ' ').replace(/\.\d+/, '').replace(/(\+00:00|Z)$/, ' UTC') : '—')

export function LeafPanel({ data }) {
  const rows = data.facts || []
  const val = (label) => (rows.find(r => r.label === label) || {}).value
  const tools = data.tools || []
  return (
    <div className="space-y-4" data-testid="org-tab-leaf">
      <div className="flex flex-wrap items-center gap-2">
        <StatusChip status={data.status && data.status.activity} testid="org-leaf-activity" />
        <StatusChip status={data.status && data.status.incidents} testid="org-leaf-incidents" />
        {data.new && <span className="rounded border border-cyan-400/40 px-1.5 py-0.5 cc-text-label text-cyan-300" data-testid="org-leaf-new">New: first seen in the last 24 hours</span>}
      </div>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
        <Tile label="Runs (7 days)" value={val('Runs (7 days)') ?? 0} testid="org-leaf-runs" />
        <Tile label="Cost (7 days)" value={usd(val('Cost (7 days)'))} testid="org-leaf-cost" />
        <Tile label="First seen" value={<span className="text-sm">{fmtTime(val('First seen'))}</span>} />
        <Tile label="Last seen" value={<span className="text-sm">{fmtTime(val('Last seen'))}</span>} testid="org-leaf-last" />
      </div>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2" data-testid="org-leaf-signals">
        <Tile label="Open incidents" value={val('Open incidents') ?? 0} testid="org-leaf-incident-count" />
        <Tile label="Guard blocks (7 days)" value={val('Guard blocks (7 days)') ?? 0} testid="org-leaf-blocks" />
        <Tile label={data.kind === 'workflow' ? 'Versions awaiting approval' : 'Approvals pending'}
          value={data.pending_approvals == null ? <span className="text-sm text-gray-400">See Approvals</span> : data.pending_approvals} testid="org-leaf-approvals" />
      </div>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm">
        {rows.filter(r => !['Runs (7 days)', 'Cost (7 days)', 'First seen', 'Last seen', 'Open incidents', 'Guard blocks (7 days)'].includes(r.label)).map(r => (
          <React.Fragment key={r.label}><dt className="text-gray-500">{r.label}</dt><dd className="text-gray-200">{typeof r.value === 'boolean' ? (r.value ? 'Yes' : 'No, found from its runs') : (r.value ?? '—')}</dd></React.Fragment>
        ))}
      </dl>
      <section aria-label="Tools it may use">
        <h3 className="text-xs font-semibold text-gray-300 mb-1">Tools it may use</h3>
        {tools.length === 0
          ? <p className="text-xs text-gray-500" data-testid="org-leaf-no-tools">No tool list is recorded for this agent.</p>
          : <ul className="divide-y divide-white/5 rounded-lg border border-white/10">{tools.map(t => (
            <li key={t.name} className="flex flex-wrap items-center gap-2 px-3 py-2 text-sm"><span className="text-gray-200">{t.name}</span><HereChip here={t.here} source={t.source} /><span className="text-xs text-gray-500">{t.why}</span></li>
          ))}</ul>}
      </section>
      {data.pending_approvals == null && data.kind !== 'workflow' && <p className="text-xs text-gray-500" data-testid="org-leaf-approvals-note">No approvals system is connected, so the count is not known here. Use the Approvals link below.</p>}
      <ul className="flex flex-wrap gap-3 text-xs" aria-label="Related pages">{(data.links || []).filter(l => l.to).map(l => <li key={l.to}><Link to={l.to} className="text-cyan-300 hover:underline">{l.label}</Link></li>)}</ul>
    </div>
  )
}

/** The organization's name: a prompt while it is still the seed placeholder, a Rename button once it has one. Only drawn for an
 *  org admin (the server says `can_rename`); the server validates again (Rust org_name_check) and audits the change. */
export function OrgNameEditor({ name, named, onSaved }) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState(named ? name : '')
  const [fail, setFail] = useState('')
  const [busy, setBusy] = useState(false)
  const ctx = useStore(s => s.catalogContext)
  const setCtx = useStore(s => s.setCatalogContext)
  const problem = orgNameProblem(value)
  const save = async (e) => {
    e.preventDefault()
    if (problem) { setFail(problem); return }
    setBusy(true); setFail('')
    try {
      const out = await orgTreeApi.rename(value.trim())
      if (ctx && setCtx) setCtx({ ...ctx, org_name: out.name })
      setEditing(false)
      onSaved(out.name)
    } catch (err) { setFail(err.message || 'The name could not be saved.') } finally { setBusy(false) }
  }
  if (!editing) {
    return (
      <div className="flex flex-wrap items-center gap-2" data-testid="org-name-bar">
        {!named && <p className="text-sm text-amber-200" data-testid="org-name-prompt">Name your organization: it is shown in place of “{ORG_DEFAULT_LABEL}” across the dashboard.</p>}
        <button type="button" onClick={() => { setValue(named ? name : ''); setEditing(true) }} data-testid="org-rename"
          className="rounded border border-cyan-400/40 px-2 py-1 text-xs text-cyan-300 focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400">{named ? 'Rename' : 'Name it'}</button>
      </div>
    )
  }
  return (
    <form onSubmit={save} className="flex flex-wrap items-end gap-2" aria-label="Organization name" data-testid="org-name-form">
      <label className="text-xs text-gray-400">Organization name
        <input value={value} onChange={e => setValue(e.target.value)} maxLength={120} autoFocus aria-invalid={!!problem && value !== ''} data-testid="org-name-input"
          className="mt-1 block w-72 max-w-full bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm" />
      </label>
      <button type="submit" disabled={busy || !!problem} className="rounded border border-cyan-400/40 px-3 py-1 text-sm text-cyan-300 disabled:opacity-40" data-testid="org-name-save">Save</button>
      <button type="button" onClick={() => { setEditing(false); setFail('') }} className="text-sm text-gray-400 hover:underline">Cancel</button>
      {(fail || (problem && value !== '')) && <Alert tone="error" testid="org-name-fail">{fail || problem}</Alert>}
      {!orgNamed(value) && value !== '' && !problem && <span className="text-xs text-gray-500">“{ORG_DEFAULT_LABEL}” is what an unnamed organization is called.</span>}
    </form>
  )
}
