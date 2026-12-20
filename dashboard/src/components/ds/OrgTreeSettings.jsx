import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { featuresApi, wsApi } from '../../workspaceApi'
import Alert from './Alert'
import EmptyState from './EmptyState'

// The settings tabs of the Organization page. Every value arrives as {value, source, here, editable, why} from the server (Rust
// org_tree): this file draws it and offers the control only when `editable` is true; a control that is off says why. Fixed-set
// fields are dropdowns whose options come from the same answer (`options`), never free text. A change calls the setting's EXISTING
// endpoint, then asks the page to read the node again so the new provenance shows.

export const HERE_WORDS = { set_here: 'Set here', inherited: 'Inherited', overridden: 'Overridden here', below: 'Granted below', not_overridable: 'Not overridable here' }

export function HereChip({ here, source, testid }) {
  const from = source && source.name && (here === 'inherited' || here === 'not_overridable') ? ` (${source.name})` : ''
  return <span data-testid={testid} data-here={here} className="inline-flex rounded border border-white/15 px-1.5 py-0.5 cc-text-label text-gray-300">{`${HERE_WORDS[here] || here}${from}`}</span>
}

export function WhyNote({ why, testid }) {
  return why ? <p className="text-xs text-gray-500" data-testid={testid}>{why}</p> : null
}

export function OpenLinks({ links }) {
  const real = (links || []).filter(l => l.to)
  if (!real.length) return null
  return <ul className="flex flex-wrap gap-3 text-xs" aria-label="Related pages">{real.map(l => <li key={l.to}><Link to={l.to} className="text-cyan-300 hover:underline">{l.label}</Link></li>)}</ul>
}

export function MembersPanel({ data, node, onChanged }) {
  const [busy, setBusy] = useState('')
  const [fail, setFail] = useState('')
  const roles = (data.options && data.options.roles) || []
  const rows = data.rows || []
  const run = async (key, fn) => {
    setBusy(key); setFail('')
    try { await fn(); onChanged() } catch (e) { setFail(e.message || 'The change was refused.') } finally { setBusy('') }
  }
  if (!rows.length) return <EmptyState testid="org-members-empty" title="No one holds a role here yet" body="Add people on the Users or Departments page; they appear here with where their role comes from." />
  return (
    <div className="space-y-3" data-testid="org-tab-members">
      {fail && <Alert tone="error" testid="org-members-fail">{fail}</Alert>}
      {!data.editable && <WhyNote why={data.why} testid="org-members-why" />}
      <div className="overflow-x-auto rounded-lg border border-white/10">
        <table className="w-full text-sm">
          <caption className="sr-only">People and roles at {node.name}</caption>
          <thead className="text-left text-xs text-gray-500"><tr><th scope="col" className="px-3 py-2">Person</th><th scope="col" className="px-3 py-2">Role</th><th scope="col" className="px-3 py-2">Level</th><th scope="col" className="px-3 py-2">Where it comes from</th><th scope="col" className="px-3 py-2"><span className="sr-only">Actions</span></th></tr></thead>
          <tbody className="divide-y divide-white/5">
            {rows.map(r => {
              const key = `${r.person}:${r.source.node_id}:${r.role}`
              return (
                <tr key={key} data-testid={`org-member-${r.person}`}>
                  <td className="px-3 py-2 text-gray-200">{r.display}</td>
                  <td className="px-3 py-2">
                    {r.editable && node.kind === 'workspace' && r.source.level === 'workspace' ? (
                      <select aria-label={`Role of ${r.display}`} value={r.role} disabled={busy === key} data-testid={`org-member-role-${r.person}`}
                        onChange={e => run(key, () => wsApi.setMember(node.id, r.person, e.target.value))}
                        className="bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1 text-sm">
                        {roles.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
                      </select>
                    ) : <span className="text-gray-300">{r.role_label || r.role}</span>}
                  </td>
                  <td className="px-3 py-2 text-gray-400" data-testid={`org-member-level-${r.person}`}>{r.level}</td>
                  <td className="px-3 py-2"><HereChip here={r.here} source={r.source} />{!r.editable && r.why ? <span className="ml-2 text-xs text-gray-500">{r.why}</span> : null}</td>
                  <td className="px-3 py-2 text-right">
                    {r.editable && node.kind === 'workspace' && r.source.level === 'workspace' && (
                      <button type="button" disabled={busy === key} onClick={() => run(key, () => wsApi.removeMember(node.id, r.person))}
                        className="text-xs text-red-300 hover:underline disabled:opacity-40" data-testid={`org-member-remove-${r.person}`}>Remove</button>
                    )}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {data.total > rows.length && <p className="text-xs text-gray-500">Showing {rows.length} of {data.total}.</p>}
      <OpenLinks links={data.links} />
    </div>
  )
}

// ---- Features ---------------------------------------------------------------------------------------------------------
const bodyFor = (scope, key, desired) => {
  const b = { id: key, desired, scope: scope.level }
  if (scope.level === 'org') b.org_id = scope.id
  if (scope.level === 'department') b.department_id = scope.id
  if (scope.level === 'workspace') b.workspace_id = scope.id
  return b
}

// A real on/off switch (role=switch, keyboard and screen-reader friendly). Read-only when the level may not change it.
function Switch({ label, on, disabled, onToggle, testid }) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={`${label}: ${on ? 'on' : 'off'}`} disabled={disabled} onClick={onToggle} data-testid={testid}
      className={`shrink-0 inline-flex items-center gap-2 rounded-full focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'}`}>
      <span className={`text-xs w-6 text-right ${on ? 'text-emerald-300' : 'text-gray-500'}`}>{on ? 'On' : 'Off'}</span>
      <span className={`relative h-5 w-9 rounded-full transition-colors ${on ? 'bg-emerald-500' : 'bg-gray-600'}`}>
        <span className={`absolute top-0.5 h-4 w-4 rounded-full bg-white shadow transition-all ${on ? 'left-[1.125rem]' : 'left-0.5'}`} />
      </span>
    </button>
  )
}

export function FeaturesPanel({ data, node, onChanged }) {
  const [busy, setBusy] = useState('')
  const [fail, setFail] = useState('')
  const [review, setReview] = useState(null) // {key, label, desired, plan}
  const [done, setDone] = useState('')
  const opts = (data.options && data.options.state) || []
  const rows = data.rows || []
  const ask = async (row, desired) => {
    setBusy(row.key); setFail(''); setDone('')
    try {
      const plan = await featuresApi.plan(bodyFor(data.scope, row.key, desired))
      const needsReview = (plan.cascades || []).length > 0 || plan.needs_approval || plan.risky
      if (!plan.ok) setFail((plan.blocks && plan.blocks[0] && plan.blocks[0].message) || 'This change is not possible here.')
      else if (plan.noop) setDone('Nothing to change.')
      else if (needsReview) setReview({ key: row.key, label: row.label, desired, plan })
      else await apply(row.key, desired)
    } catch (e) {
      const blocked = e.body && e.body.plan && e.body.plan.blocks && e.body.plan.blocks[0]
      setFail(blocked ? blocked.message : (e.message || 'The change was refused.'))
    } finally { setBusy('') }
  }
  const apply = async (key, desired) => {
    setBusy(key)
    try {
      const out = await featuresApi.switch(bodyFor(data.scope, key, desired))
      setReview(null)
      setDone(out && out.pending ? 'Sent for a second approver; nothing changes until it is approved.' : 'Saved. The change is in the audit log.')
      if (!(out && out.pending)) onChanged()
    } catch (e) {
      const blocked = e.body && e.body.plan && e.body.plan.blocks && e.body.plan.blocks[0]
      setFail(blocked ? blocked.message : (e.message || 'The change was refused.'))
    } finally { setBusy('') }
  }
  if (!rows.length) return <EmptyState testid="org-features-empty" title="No switchable features" body="Every feature here is part of the core." />
  const cats = [...new Set(rows.map(r => r.category))]
  return (
    <div className="space-y-3" data-testid="org-tab-features">
      {fail && <Alert tone="error" testid="org-features-fail">{fail}</Alert>}
      {done && <Alert tone="ok" testid="org-features-done">{done}</Alert>}
      {!data.editable && <WhyNote why={data.why} testid="org-features-why" />}
      {data.affects && data.affects.workspaces > 0 && data.editable && <p className="text-xs text-gray-500" data-testid="org-features-affects">A switch here reaches the {data.affects.workspaces} workspace{data.affects.workspaces === 1 ? '' : 's'} below; a lower level can only narrow it.</p>}
      <p className="text-xs text-gray-500" data-testid="org-features-inherit-note">Features follow the install setting unless a row says it is set or overridden here.</p>
      {review && (
        <div role="dialog" aria-label={`Review: ${review.label}`} className="rounded-lg border border-amber-500/30 bg-amber-500/[0.07] p-3 space-y-2" data-testid="org-features-review">
          <p className="text-sm text-amber-100">Turn {review.label} {review.desired}?</p>
          <ul className="text-xs text-amber-100/90 list-disc pl-4">{(review.plan.consequences || []).map(c => <li key={c}>{c}</li>)}{(review.plan.cascades || []).map(c => <li key={c.id}>{c.reason}</li>)}</ul>
          {review.plan.needs_approval && <p className="text-xs text-amber-200">This needs a second administrator to approve it.</p>}
          <div className="flex gap-2">
            <button type="button" disabled={!!busy} onClick={() => apply(review.key, review.desired)} className="rounded border border-cyan-400/40 px-3 py-1 text-sm text-cyan-300 disabled:opacity-40" data-testid="org-features-apply">Apply</button>
            <button type="button" onClick={() => setReview(null)} className="rounded border border-white/20 px-3 py-1 text-sm text-gray-300">Cancel</button>
          </div>
        </div>
      )}
      {cats.map(cat => (
        <section key={cat} aria-label={cat}>
          <h3 className="text-xs font-semibold text-gray-400 mb-1">{cat}</h3>
          <ul className="grid grid-cols-1 lg:grid-cols-2 gap-2">
            {rows.filter(r => r.category === cat).map(r => {
              // "Turned off: it is off until..." only repeats the state; keep the reasons that tell the reader something new.
              const note = !r.editable && r.why && !/^Turned off:/.test(r.why) ? r.why : ''
              return (
                <li key={r.key} className="flex items-center justify-between gap-3 rounded-lg border border-white/10 px-3 py-2 min-h-[3.25rem]" data-testid={`org-feature-${r.key}`}>
                  <div className="min-w-0">
                    <div className="text-sm text-gray-200 truncate" title={r.label}>{r.label}</div>
                    {(r.here !== 'inherited' || note) && (
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-gray-500">
                        {r.here !== 'inherited' && <HereChip here={r.here} source={r.source} />}
                        {note}
                      </div>
                    )}
                  </div>
                  <Switch label={r.label} on={r.value === 'on'} disabled={!r.editable || busy === r.key}
                    testid={r.editable ? `org-feature-select-${r.key}` : `org-feature-value-${r.key}`}
                    onToggle={() => ask(r, r.value === 'on' ? 'off' : 'on')} />
                </li>
              )
            })}
          </ul>
        </section>
      ))}
      <OpenLinks links={data.links} />
    </div>
  )
}
