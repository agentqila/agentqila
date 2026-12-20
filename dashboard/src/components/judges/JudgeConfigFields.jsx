import React from 'react'
import useLoad from '../ds/useLoad'
import { jget } from './judgesApi'
import { CheckGroup, ChipInput, Field, INPUT, Select } from './JudgesShared'
import { configOptions, isFreeKind } from './judgesConfigLogic'

// The definition of a judge beyond its criteria: kind, check, pass threshold, what happens on a fail, spend and timeout,
// reliability, data handling. Every fixed set comes from the Rust schema (GET /api/judges/schema > config); Rust validates the body.

const Section = ({ title, children, open = false, testid }) => (
  <details className="glass-card p-2" open={open} data-testid={testid}>
    <summary className="cursor-pointer text-xs font-semibold text-gray-200">{title}</summary>
    <div className="mt-2 space-y-3">{children}</div>
  </details>
)

/** Checkboxes where some rows are unavailable: they stay visible, disabled, with the reason (the schema says why). */
function ActionGroup({ id, legend, rows, value, onChange, disabled }) {
  const toggle = (v, on) => onChange(on ? [...value.filter((x) => x !== v), v] : value.filter((x) => x !== v))
  return (
    <fieldset className="space-y-1" data-testid={`${id}-group`}>
      <legend className="block text-xs text-gray-300">{legend}</legend>
      <ul className="flex flex-wrap gap-x-3 gap-y-1">
        {rows.map((r) => (
          <li key={r.value} className="text-xs text-gray-200" title={r.reason || undefined}>
            <label className="inline-flex items-center gap-1 font-mono">
              <input type="checkbox" checked={value.includes(r.value)} disabled={disabled || r.disabled} onChange={(e) => toggle(r.value, e.target.checked)} />
              {r.label}{r.disabled ? ' (not available)' : ''}
            </label>
          </li>
        ))}
      </ul>
    </fieldset>
  )
}

const Num = ({ id, value, onChange, disabled, w = 'w-24', step = 'any', min = '0' }) => (
  <input id={id} type="number" min={min} step={step} className={`${INPUT} ${w}`} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} />
)

function CheckFields({ o, check, setCheck, disabled }) {
  const set = (k) => (v) => setCheck({ ...check, [k]: v })
  return (
    <div className="space-y-2" data-testid="judge-check-fields">
      <div className="flex flex-wrap gap-4">
        <Field label="Check" htmlFor="check-type"><Select id="check-type" value={check.type} rows={o.checkTypes} onChange={set('type')} disabled={disabled} /></Field>
        <Field label="Reads" htmlFor="check-target"><Select id="check-target" value={check.target} rows={o.targets} onChange={set('target')} disabled={disabled} /></Field>
      </div>
      {check.type === 'regex' ? (
        <div className="flex flex-wrap gap-4">
          <Field label="Pattern" htmlFor="check-pattern" hint="At most 500 characters."><input id="check-pattern" className={`${INPUT} w-72`} value={check.pattern} disabled={disabled} onChange={(e) => set('pattern')(e.target.value)} /></Field>
          <Field label="The text" htmlFor="check-must"><Select id="check-must" value={check.must} rows={o.regexMusts} onChange={set('must')} disabled={disabled} /></Field>
        </div>
      ) : null}
      {check.type === 'contains' ? (
        <div className="space-y-2">
          <ChipInput id="check-words" label="Words or phrases" value={check.words} onChange={set('words')} disabled={disabled} placeholder="a word, press Enter" />
          <Field label="Operator" htmlFor="check-operator"><Select id="check-operator" value={check.operator} rows={o.containsOps} onChange={set('operator')} disabled={disabled} /></Field>
        </div>
      ) : null}
      {check.type === 'length' ? (
        <div className="flex flex-wrap gap-4">
          <Field label="Unit" htmlFor="check-unit"><Select id="check-unit" value={check.unit} rows={o.lengthUnits} onChange={set('unit')} disabled={disabled} /></Field>
          <Field label="Minimum" htmlFor="check-min"><Num id="check-min" value={check.min} onChange={set('min')} disabled={disabled} step="1" /></Field>
          <Field label="Maximum" htmlFor="check-max"><Num id="check-max" value={check.max} onChange={set('max')} disabled={disabled} step="1" /></Field>
        </div>
      ) : null}
      {check.type === 'json_schema' ? (
        <Field label="JSON schema" htmlFor="check-schema" hint="type, enum, required, properties, items, minimum, maximum, minLength, maxLength, minItems, maxItems.">
          <textarea id="check-schema" className={`${INPUT} w-full`} rows={5} value={check.schema} disabled={disabled} onChange={(e) => set('schema')(e.target.value)} />
        </Field>
      ) : null}
      {check.type === 'regex' || check.type === 'contains' ? (
        <label className="inline-flex items-center gap-1 text-xs text-gray-200 font-mono"><input type="checkbox" checked={!!check.case_insensitive} disabled={disabled} onChange={(e) => set('case_insensitive')(e.target.checked)} />ignore case</label>
      ) : null}
      <p className="cc-text-meta text-gray-500">A check runs inside the dashboard: no model call, no cost. PII and secret checks use the same scanner as the privacy guard.</p>
    </div>
  )
}

/** The configuration editor. `cfg` is configuration form state (judgesConfigLogic), `setCfg` replaces it. */
export default function JudgeConfigFields({ schema, cfg, setCfg, disabled }) {
  const o = configOptions(schema)
  const set = (k) => (v) => setCfg({ ...cfg, [k]: v })
  return (
    <div className="space-y-3" data-testid="judge-config">
      <Field label="Kind of judge" htmlFor="cfg-kind" hint={cfg.legacy ? 'Saved before configuration existed: it keeps its old behaviour until you save a change.' : 'A model judge scores with a prompt; a check is a rule run locally; a webhook asks your own service.'}>
        <Select id="cfg-kind" value={cfg.kind} rows={o.kinds} onChange={set('kind')} disabled={disabled} />
      </Field>
      {cfg.kind === 'deterministic' ? <CheckFields o={o} check={cfg.check} setCheck={set('check')} disabled={disabled} /> : null}
      {cfg.kind === 'webhook' ? (
        <div className="flex flex-wrap gap-4" data-testid="judge-webhook-fields">
          <Field label="Webhook URL" htmlFor="cfg-webhook-url" hint="https only, a public host. Needs a review and your organization's permission."><input id="cfg-webhook-url" className={`${INPUT} w-80`} value={cfg.webhook.url} disabled={disabled} onChange={(e) => set('webhook')({ ...cfg.webhook, url: e.target.value })} /></Field>
          <Field label="Signing secret variable" htmlFor="cfg-webhook-secret" hint="The NAME of an environment variable, never the secret."><input id="cfg-webhook-secret" className={`${INPUT} w-56`} value={cfg.webhook.secret_env} disabled={disabled} onChange={(e) => set('webhook')({ ...cfg.webhook, secret_env: e.target.value })} /></Field>
        </div>
      ) : null}
      <div className="flex flex-wrap gap-4">
        <Field label="Pass threshold" htmlFor="cfg-threshold" hint="A score at or above this passes (0 to 1)."><Num id="cfg-threshold" value={cfg.pass_threshold} onChange={set('pass_threshold')} disabled={disabled} step="0.05" /></Field>
        <Field label="Mode" htmlFor="cfg-mode" hint="Judges run after a run finishes."><Select id="cfg-mode" value={cfg.mode} rows={o.modes.filter((m) => !m.disabled)} onChange={set('mode')} disabled={disabled} /></Field>
        <Field label="When live" htmlFor="cfg-run-mode" hint="Test mode scores but takes no action."><Select id="cfg-run-mode" value={cfg.run_mode} rows={o.runModes} onChange={set('run_mode')} disabled={disabled} /></Field>
      </div>
      <ActionGroup id="cfg-on-fail" legend="On a fail" rows={o.actions} value={cfg.on_fail} onChange={set('on_fail')} disabled={disabled} />
      <ActionGroup id="cfg-on-pass" legend="On a pass" rows={o.actions.filter((a) => a.value === 'tag')} value={cfg.on_pass} onChange={set('on_pass')} disabled={disabled} />
      {cfg.on_fail.includes('tag') || cfg.on_pass.includes('tag') ? (
        <Field label="Tag" htmlFor="cfg-tag" hint="Lower-case letters, digits, _ : -"><input id="cfg-tag" className={`${INPUT} w-48`} value={cfg.tag} disabled={disabled} onChange={(e) => set('tag')(e.target.value)} /></Field>
      ) : null}
      <Section title="Spend, timeout and reliability" testid="cfg-reliability">
        <div className="flex flex-wrap gap-4">
          <Field label="Daily cap, USD (this judge)" htmlFor="cfg-cap" hint="Reserved in the same hard gate as the rule and workspace caps."><Num id="cfg-cap" value={cfg.daily_cap_usd} onChange={set('daily_cap_usd')} disabled={disabled || isFreeKind(cfg.kind)} /></Field>
          <Field label="Timeout, ms" htmlFor="cfg-timeout"><Num id="cfg-timeout" value={cfg.timeout_ms} onChange={set('timeout_ms')} disabled={disabled} step="100" min="500" /></Field>
          <Field label="Retries" htmlFor="cfg-retries"><Num id="cfg-retries" value={cfg.retries} onChange={set('retries')} disabled={disabled} step="1" /></Field>
          <Field label="If the judge fails" htmlFor="cfg-failure" hint="Fail open: a failure is not a fail. Fail closed: it counts as one."><Select id="cfg-failure" value={cfg.failure_policy} rows={o.failurePolicies} onChange={set('failure_policy')} disabled={disabled} /></Field>
        </div>
        {!isFreeKind(cfg.kind) ? (
          <p className="cc-text-meta text-gray-500" data-testid="cfg-fallback-note">The fallback model is the one set on the Judge role in Model connections; it is tried once and capped like any call.</p>
        ) : null}
      </Section>
      <Section title="Data handling" testid="cfg-data">
        <label className="inline-flex items-center gap-1 text-xs text-gray-200 font-mono"><input type="checkbox" checked={cfg.redact_pii} disabled={disabled} onChange={(e) => set('redact_pii')(e.target.checked)} />remove PII before anything is sent</label>
        <p className="cc-text-meta text-gray-500">Secrets are always removed. Only the evidence you ticked is shown to the judge.</p>
        <Field label="Keep with each result" htmlFor="cfg-storage" hint="A reason is kept only when content storage is on and your organization allows it."><Select id="cfg-storage" value={cfg.result_storage} rows={o.storage} onChange={set('result_storage')} disabled={disabled} /></Field>
      </Section>
      <Section title="Applies to, owner and alerts" testid="cfg-scope">
        <ChipInput id="cfg-agents" label="Only these agents (empty: all)" value={cfg.agents} onChange={set('agents')} disabled={disabled} placeholder="an agent name, press Enter" />
        <ChipInput id="cfg-apps" label="Only these applications (empty: all)" value={cfg.applications} onChange={set('applications')} disabled={disabled} placeholder="an application id, press Enter" />
        <ChipInput id="cfg-tags" label="Tags" value={cfg.tags} onChange={set('tags')} disabled={disabled} placeholder="a tag, press Enter" />
        <Field label="Team" htmlFor="cfg-team"><input id="cfg-team" className={`${INPUT} w-56`} value={cfg.team} disabled={disabled} onChange={(e) => set('team')(e.target.value)} /></Field>
        <div className="flex flex-wrap gap-4">
          <Field label="Alert when pass rate falls under" htmlFor="cfg-breach-rate" hint="0 to 1, over the last 24 hours."><Num id="cfg-breach-rate" value={cfg.breach_rate} onChange={set('breach_rate')} disabled={disabled} step="0.05" /></Field>
          <Field label="At least this many scored runs" htmlFor="cfg-breach-n"><Num id="cfg-breach-n" value={cfg.breach_samples} onChange={set('breach_samples')} disabled={disabled} step="1" /></Field>
        </div>
        <BreachConnectors value={cfg.breach_connectors || []} onChange={set('breach_connectors')} disabled={disabled} />
      </Section>
    </div>
  )
}

/** Alert connectors (Integrations) a breach is sent through: a multi-select of the connectors that exist, never a typed URL. */
function BreachConnectors({ value, onChange, disabled }) {
  const [q] = useLoad(() => jget('/api/connectors'), [])
  const rows = ((q.data && q.data.connectors) || []).filter((c) => String(c.kind).startsWith('alert_')).map((c) => ({ value: c.connector_id, label: `${c.name} (${c.kind.replace('alert_', '')})` }))
  if (q.loading) return <p className="cc-text-meta text-gray-500" data-testid="cfg-breach-loading">Loading alert connectors...</p>
  if (!rows.length) return <p className="cc-text-meta text-gray-500" data-testid="cfg-breach-none">No alert connector yet. Add a Slack, Teams or webhook connector under Connect > Integrations to be told when a judge falls under its minimum.</p>
  return <CheckGroup id="cfg-breach-connectors" legend="Send a breach through" rows={rows} value={value} onChange={onChange} disabled={disabled} />
}
