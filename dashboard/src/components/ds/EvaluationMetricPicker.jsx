import React, { useState } from 'react'
import ParityBadge from './ParityBadge.jsx'

export default function EvaluationMetricPicker({ catalog, value, onChange, label, inheritedConfig }) {
  const [search, setSearch] = useState('')
  let config
  try { config = JSON.parse(value) } catch { return <p role="status">Fix the configuration JSON to select metrics.</p> }
  if (!config || Array.isArray(config) || typeof config !== 'object') return <p>Configuration must be an object.</p>
  const metrics = config.evaluation?.metrics || {}
  const inherited = inheritedConfig?.evaluation?.metrics || {}
  const change = (id, setting) => {
    const next = { ...metrics }
    if (setting === null) delete next[id]
    else next[id] = setting
    onChange(JSON.stringify({ ...config, evaluation: { ...config.evaluation, metrics: next } }, null, 2))
  }
  const visible = catalog.filter(metric => `${metric.name} ${metric.category} ${metric.description}`.toLowerCase().includes(search.toLowerCase()))
  return <fieldset className="space-y-2 border border-white/10 rounded p-3">
    <legend className="text-sm text-cyan-300">{label}</legend>
    <label className="block text-sm">Evaluation mode <select aria-label={`${label} evaluation mode`} value={typeof config.evaluation?.enabled === 'boolean' ? String(config.evaluation.enabled) : 'inherit'} onChange={event => {
      const evaluation = { ...config.evaluation }
      if (event.target.value === 'inherit') delete evaluation.enabled
      else evaluation.enabled = event.target.value === 'true'
      onChange(JSON.stringify({ ...config, evaluation }, null, 2))
    }} className="bg-gray-900 border border-white/20 rounded p-1 ml-2"><option value="inherit">Inherit</option><option value="true">On</option><option value="false">Off</option></select></label>
    <p className="text-xs text-gray-400">An inherited Off takes precedence over a child On. Switching Off preserves selected metrics and thresholds. Save the configuration to apply.</p>
    <label className="block text-sm">Judge content permission <select aria-label={`${label} judge content permission`} value={typeof config.evaluation?.judge_content === 'boolean' ? String(config.evaluation.judge_content) : 'inherit'} onChange={event => {
      const evaluation = { ...config.evaluation }
      if (event.target.value === 'inherit') delete evaluation.judge_content
      else evaluation.judge_content = event.target.value === 'true'
      onChange(JSON.stringify({ ...config, evaluation }, null, 2))
    }} className="bg-gray-900 border border-white/20 rounded p-1 ml-2"><option value="inherit">Inherit</option><option value="true">Allow</option><option value="false">Deny</option></select></label>
    <p className="text-xs text-gray-400">Workspace defaults must explicitly Allow judge content. Applications and agents can only narrow that permission. Sealed mode and client content restrictions still apply.</p>
    <input aria-label={`${label} search`} placeholder="Search groundedness, tools, MCP..." className="w-full bg-transparent border border-white/20 rounded p-2 text-sm" value={search} onChange={event => setSearch(event.target.value)} />
    <p className="text-xs text-gray-400">Select metrics and minimum scores (0–1, higher is better). Requires an evaluator adapter and the evidence listed below. Missing evidence means not evaluated, never a passing score. Inherited requirements remain in effect.</p>
    <div className="max-h-80 overflow-y-auto space-y-2">{visible.map(metric => <div key={metric.id} className="border-b border-white/10 pb-2">
      {Object.hasOwn(inherited, metric.id) ? <p className="text-xs text-cyan-300">Inherited requirement: minimum score {inherited[metric.id].threshold ?? metric.default_threshold}. A local override can only raise this threshold.</p> : null}
      <div className="flex items-center gap-2"><label className="flex-1 text-sm"><input type="checkbox" checked={Object.hasOwn(metrics, metric.id)} onChange={event => change(metric.id, event.target.checked ? { threshold: Math.max(metric.default_threshold, inherited[metric.id]?.threshold ?? 0) } : null)} /> {metric.name} <span className="text-xs text-gray-400">({metric.category}){Object.hasOwn(inherited, metric.id) ? ' — local override' : ''}</span></label>
        {Object.hasOwn(metrics, metric.id) ? <input aria-label={`${metric.name} threshold`} type="number" min="0" max="1" step="0.05" value={metrics[metric.id]?.threshold ?? metric.default_threshold} onChange={event => { const n = Number(event.target.value); if (event.target.value !== '' && Number.isFinite(n) && n >= 0 && n <= 1) change(metric.id, { threshold: n }) }} className="w-20 bg-transparent border border-white/20 rounded p-1" /> : null}</div>
      <p className="text-xs text-gray-400">{metric.description} Requires: {metric.requires.join(', ')}.</p>
      <p className="text-xs text-gray-400">{metric.implementation || 'Adapter unavailable: reported as not evaluated'} · {metric.source === 'custom' ? 'Application-specific evidence required' : <a href={metric.source} target="_blank" rel="noreferrer" className="text-cyan-300 underline">Definition reference</a>} � <ParityBadge metric={metric} /></p>
    </div>)}</div>
    {!visible.length ? <p className="text-sm">No matching metrics.</p> : null}
    {Object.keys(metrics).filter(id => !catalog.some(metric => metric.id === id)).map(id => <p key={id} className="text-xs">Custom metric: {id} (configured in JSON)</p>)}
  </fieldset>
}
