import React, { useState } from 'react'
import { environmentChoices, environmentProblem, agentChoices, ID_PATTERN, LIMITS, readLimits, writeLimit } from '../../ds/applicationsView'

const OTHER = '__other__'
const field = 'rounded border border-white/20 bg-transparent px-2 py-1 text-sm text-gray-200'

/* A fixed-set value that the server also accepts as any id: a dropdown of the usual choices, and "Other..." which opens a text
   box for the rest. `choices` are the dropdown values; `value` is whatever is currently set. */
function ChoiceWithOther({ label, value, choices, onChange, validate, otherLabel = 'Other...', required, maxLength, placeholder, testid }) {
  const known = choices.includes(value)
  const [custom, setCustom] = useState(!known && value !== '')
  const showText = custom || (!known && value !== '')
  const problem = showText && value !== '' ? validate(value) : ''
  return <span className="inline-flex flex-wrap items-center gap-1" data-testid={testid}>
    <label>{label} <select required={required} className={field} value={showText ? OTHER : value} aria-label={label}
      onChange={e => { if (e.target.value === OTHER) { setCustom(true); onChange('') } else { setCustom(false); onChange(e.target.value) } }}>
      {!required || !value ? <option value="">{placeholder || 'Choose'}</option> : null}
      {choices.map(c => <option key={c} value={c}>{c}</option>)}
      <option value={OTHER}>{otherLabel}</option>
    </select></label>
    {showText ? <input aria-label={`${label} (custom)`} className={field} maxLength={maxLength} value={value} placeholder="custom value" required={required}
      aria-invalid={problem ? 'true' : undefined} onChange={e => onChange(e.target.value)} /> : null}
    {problem ? <span role="alert" className="text-xs text-amber-300">{problem}</span> : null}
  </span>
}

/** Environment of a new application: development, staging, production, any already used in the workspace, or a custom id. */
export function EnvironmentField({ value, onChange, apps }) {
  return <ChoiceWithOther label="Environment" value={value} choices={environmentChoices(apps)} onChange={onChange} validate={environmentProblem}
    required maxLength={48} testid="application-environment" />
}

/** The agent to add to an application's settings: the workspace's agents and those seen in the application's runs, or a new id. */
export function AgentIdField({ value, onChange, registry, appAgents, configured }) {
  return <ChoiceWithOther label="Agent ID" value={value} choices={agentChoices(registry, appAgents, configured)} onChange={onChange}
    validate={v => (ID_PATTERN.test(v) ? '' : 'Use letters, digits, dot, dash or underscore (at most 64).')} otherLabel="New agent ID..." maxLength={64}
    placeholder="Choose an agent" testid="application-agent-id" />
}

function LimitInput({ value, json, name, label, onChange }) {
  const spec = LIMITS[name]
  const [draft, setDraft] = useState(null)  // what is being typed; the JSON value is shown when not typing
  const shown = draft ?? value
  const bad = draft !== null && draft !== '' && writeLimit(json, name, draft) === null
  return <label className="text-sm text-gray-300">{spec.label}
    <input type="number" aria-label={`${label} ${spec.label}`} className={`${field} ml-2 w-28`} min={spec.min} max={spec.max} step={spec.step}
      placeholder="inherit" value={shown} aria-invalid={bad ? 'true' : undefined}
      onChange={e => { setDraft(e.target.value); const next = writeLimit(json, name, e.target.value); if (next) onChange(next) }} onBlur={() => setDraft(null)} />
    <span className={`block text-xs ${bad ? 'text-amber-300' : 'text-gray-400'}`}>{bad ? `Must be between ${spec.min} and ${spec.max.toLocaleString('en-US')}.` : `${spec.help} Empty inherits.`}</span></label>
}

/** Sampling rate and evaluation budget as number inputs over the settings JSON (the JSON stays editable below as advanced). */
export function EvaluationLimits({ value, onChange, label }) {
  const limits = readLimits(value)
  if (!limits) return null  // the JSON is being fixed by hand; the metric picker already says so
  return <fieldset className="flex flex-wrap items-end gap-3 border border-white/10 rounded p-3" data-testid="evaluation-limits">
    <legend className="text-sm text-cyan-300">{label}</legend>
    {Object.keys(LIMITS).map(key => <LimitInput key={key} name={key} value={limits[key]} json={value} label={label} onChange={onChange} />)}
  </fieldset>
}
