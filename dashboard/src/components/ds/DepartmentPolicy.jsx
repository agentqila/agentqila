import React, { useState } from 'react'
import useLoad from './useLoad'
import ParityBadge from './ParityBadge.jsx'
import { accountApi } from '../../workspaceApi'

const input = 'bg-gray-900 text-gray-200 rounded border border-white/20 p-2 text-sm'
const button = 'rounded border border-cyan-400/40 px-3 py-2 text-sm text-cyan-300 disabled:opacity-40'

function Editor({ department, saved, reload }) {
  const [policy, setPolicy] = useState(saved.policy)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const change = (section, key, value) => setPolicy(old => {
    const fields = { ...old[section], [key]: value }
    if (value === undefined) delete fields[key]
    return { ...old, [section]: fields }
  })
  const metrics = policy.requirements?.metrics || {}
  return <form className="space-y-3" onSubmit={async event => {
    event.preventDefault(); setBusy(true); setMessage('')
    try {
      await accountApi.saveDepartmentPolicy(department, { expected_version: saved.policy_version, policy })
      setMessage('Saved. Connected applications retrieve the new policy on their next configuration refresh.'); reload()
    } catch (error) { setMessage(error.message) } finally { setBusy(false) }
  }}>
    <p className="text-sm text-gray-400">Policy version {saved.policy_version}. These rules apply to every application and agent in this department. Existing workspace restrictions remain in force.</p>
    <label className="block text-sm">Optional evaluation default <select className={input} value={policy.defaults?.enabled === undefined ? '' : String(policy.defaults.enabled)} onChange={e => change('defaults', 'enabled', e.target.value === '' ? undefined : e.target.value === 'true')}>
      <option value="">Application chooses</option><option value="true">On by default</option><option value="false">Off by default</option>
    </select></label>
    <label className="block text-sm"><input type="checkbox" checked={policy.permissions?.enabled === false} onChange={e => change('permissions', 'enabled', e.target.checked ? false : undefined)} /> Prohibit evaluations</label>
    <label className="block text-sm"><input type="checkbox" checked={policy.permissions?.judge_content === false} onChange={e => change('permissions', 'judge_content', e.target.checked ? false : undefined)} /> Prohibit sending content to an evaluation judge</label>
    <label className="block text-sm">Maximum sampling rate <input className={input} aria-label="Maximum sampling rate" type="number" min="0" max="1" step="0.01" value={policy.permissions?.sample_rate ?? ''} onChange={e => change('permissions', 'sample_rate', e.target.value === '' ? undefined : Number(e.target.value))} placeholder="No department ceiling" /></label>
    <details><summary className="text-cyan-300">Required metrics when evaluation is enabled</summary>
      <p className="text-xs text-gray-400">Select multiple metrics. Applications can add metrics and raise thresholds. Missing evidence is reported as not evaluated.</p>
      {(saved.metric_catalog || []).map(metric => <label className="flex gap-2 items-center text-sm py-1" key={metric.id}>
        <input type="checkbox" checked={Object.hasOwn(metrics, metric.id)} onChange={e => {
          const next = { ...metrics }; if (e.target.checked) next[metric.id] = { threshold: metric.default_threshold }; else delete next[metric.id]
          change('requirements', 'metrics', next)
        }} />{metric.name} {metric.status !== 'available' ? '(adapter unavailable)' : ''} <ParityBadge metric={metric} />
        {Object.hasOwn(metrics, metric.id) ? <input aria-label={`${metric.name} minimum threshold`} className={input} type="number" min="0" max="1" step="0.01" value={metrics[metric.id].threshold ?? 0.5} onChange={e => change('requirements', 'metrics', { ...metrics, [metric.id]: { threshold: Number(e.target.value) } })} /> : null}
      </label>)}
    </details>
    <button disabled={busy} className={button}>Save department policy</button>
    {message ? <p role="status" className="text-sm">{message}</p> : null}
  </form>
}

export default function DepartmentPolicy({ department }) {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.departmentPolicy(department), [department])
  if (error) return <p role="alert">{error}</p>
  if (loading || !data) return <p>Loading policy…</p>
  return <Editor key={`${department}:${data.policy_version}`} department={department} saved={data} reload={reload} />
}
