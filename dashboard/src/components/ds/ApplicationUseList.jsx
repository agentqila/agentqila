import React, { useEffect, useState } from 'react'
import { TABS, agentRows, enforcePreview, modeOptions, narrowChoices, tabRows, useReasonText } from '../../ds/useListView'

// The application use list (docs/application-use-list.md): the explicit grants from resources to this application,
// by kind, with observed use, the observe/enforce mode and per-agent narrowing. Workspace administrators only (the
// server answers 403 otherwise). Every verdict and the effective sets are the server's (Rust's); this only renders.
export default function ApplicationUseList({ url, request, disabled }) {
  const [view, setView] = useState(null)
  const [observed, setObserved] = useState(null)
  const [tab, setTab] = useState('agents')
  const [target, setTarget] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    let live = true
    setView(null); setObserved(null); setError('')
    Promise.all([request(url), request(`${url}/observed`)]).then(([v, o]) => { if (live) { setView(v); setObserved(o); setTarget(v.mode) } },
      e => { if (live && e.name !== 'AbortError') setError(e.message) })
    return () => { live = false }
  }, [url])
  const save = async body => {
    setBusy(true); setError('')
    try { const v = await request(url, 'PUT', { expected_version: view.version, ...body }); setView(v); setTarget(v.mode) } catch (e) { if (e.name !== 'AbortError') setError(e.message) } finally { setBusy(false) }
  }
  const narrow = async (agent, keep) => {
    setBusy(true); setError('')
    const agentUrl = url.replace(/\/use-list$/, `/agents/${encodeURIComponent(agent)}/use-list`)
    try { setView(await request(agentUrl, 'PUT', { expected_version: view.version, keep })) } catch (e) { if (e.name !== 'AbortError') setError(e.message) } finally { setBusy(false) }
  }
  if (error && !view) return <p role="alert" className="text-xs text-red-300">Use list unavailable: {error}</p>
  if (!view) return <p className="text-xs text-gray-400">Loading the use list...</p>
  const modes = modeOptions(view.options)
  const preview = enforcePreview(view, target)
  const button = 'rounded border border-cyan-400/40 px-2 py-0.5 text-xs text-cyan-300 disabled:opacity-40'
  const choices = narrowChoices(view)
  return <section className="space-y-2" data-testid="application-use-list">
    <h5 className="text-sm font-bold">Use list</h5>
    <p className="text-xs text-gray-400">What this application&rsquo;s agents may use: explicit grants from resources to the application. Resources keep their one owner; nothing is copied. An agent can only remove entries.</p>
    {error ? <p role="alert" className="text-xs text-red-300">{error}</p> : null}
    <div className="flex flex-wrap items-center gap-2">
      <label className="text-xs text-gray-300">Mode <select aria-label="Use list mode" className="bg-gray-900 rounded p-1" value={target} disabled={disabled || busy} onChange={e => setTarget(e.target.value)}>
        {modes.map(m => <option key={m.value} value={m.value}>{m.label}</option>)}</select></label>
      <button className={button} disabled={disabled || busy || target === view.mode} onClick={() => save({ mode: target })}>Apply mode</button>
      <span className="text-xs text-gray-400" role="status" data-testid="use-list-preview">{preview.text}</span>
    </div>
    <div role="tablist" aria-label="Use list" className="flex gap-1">
      {TABS.map(t => <button key={t.id} role="tab" aria-selected={tab === t.id} className={`px-2 py-0.5 text-xs rounded ${tab === t.id ? 'bg-cyan-500/20 text-cyan-200' : 'text-gray-400'}`} onClick={() => setTab(t.id)}>{t.label}</button>)}
    </div>
    {tab === 'agents' ? <ul role="tabpanel" className="text-xs text-gray-300 space-y-1">
      {agentRows(view).map(a => <li key={a.key} className="flex flex-wrap items-center gap-2">
        <span className="font-mono">{a.agent}</span><span className="text-gray-400">{a.summary}</span>
        <select multiple aria-label={`Entries agent ${a.agent} keeps`} className="bg-gray-900 rounded p-1" disabled={disabled || busy}
          value={a.keep || a.effective} onChange={e => narrow(a.agent, Array.from(e.target.selectedOptions, o => o.value))}>
          {choices.map(c => <option key={c} value={c}>{c}</option>)}</select>
        {a.narrowed ? <button className={button} disabled={disabled || busy} onClick={() => narrow(a.agent, null)}>Use the application&rsquo;s list</button> : null}
      </li>)}
      {!agentRows(view).length ? <li className="text-gray-400">No registered agents: the runtime connects as the application.</li> : null}
    </ul> : <table role="tabpanel" className="text-xs text-gray-300 w-full">
      <thead><tr className="text-left text-gray-400"><th>Resource</th><th>Status</th><th>Observed</th><th /></tr></thead>
      <tbody>{tabRows(view, tab).map(r => <tr key={r.key}>
        <td className="font-mono">{r.name}{r.capmesh ? <span title={r.capmesh.title} aria-label={r.capmesh.text}
          data-testid={r.capmesh.suspended ? 'capmesh-suspended' : 'capmesh-badge'}
          className={`ml-2 inline-block rounded border px-1 cc-text-label font-sans whitespace-nowrap ${r.capmesh.cls}`}>{r.capmesh.suspended ? '⯃ Suspended in CapMesh' : r.capmesh.label}</span> : null}</td>
        <td><span title={r.badge.label} aria-label={r.badge.label} className={r.badge.status === 'allowed' ? 'text-green-300' : r.badge.status === 'warning' ? 'text-amber-300' : 'text-gray-400'}>{r.badge.icon}</span></td>
        <td className="text-gray-400">{r.seen_label}</td>
        <td className="text-right">{r.granted
          ? <button className={button} disabled={disabled || busy} onClick={() => save({ remove: [r.asset_id] })}>Remove grant</button>
          : <button className={button} disabled={disabled || busy} onClick={() => save({ add: [r.asset_id] })}>Grant</button>}</td>
      </tr>)}
      {!tabRows(view, tab).length ? <tr><td colSpan={4} className="text-gray-400">Nothing of this kind in catalogs bound to this workspace.</td></tr> : null}</tbody>
    </table>}
    {observed && observed.would_deny && observed.would_deny.length ? <details><summary className="text-xs text-cyan-300 cursor-pointer">Would have been denied, last {observed.days} days ({observed.would_deny_calls})</summary>
      <ul className="text-xs text-gray-300">{observed.would_deny.map(w => <li key={`${w.tool}:${w.reason}`}><span className="font-mono">{w.tool}</span> · {useReasonText(w.reason)} · {w.count}</li>)}</ul></details> : null}
    {observed && observed.unused_grants && observed.unused_grants.length ? <p className="text-xs text-gray-400">Unused grants (last {observed.days} days): {observed.unused_grants.map(g => g.name).join(', ')}</p> : null}
  </section>
}
