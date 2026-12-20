import React, { useEffect, useRef, useState } from 'react'
import useLoad from '../ds/useLoad'
import useUnsavedChanges from '../ds/useUnsavedChanges'
import EmptyState from '../ds/EmptyState'
import { jget, jsend, useJudgeSchema, useTargetVersions } from './judgesApi'
import { BTN, BTN_MAIN, ChipInput, ErrorList, Field, INPUT, LoadState, PageShell, Pill, Select, Td, Th } from './JudgesShared'
import {
  STATE_TONE, blankRule, canWrite, capMissing, defaultCap, errorLines, filterSummary, fmtUsd, formFromRule, isDirty, optionsFrom, previewBody,
  previewErrors, previewLines, ruleActions, ruleBody, ruleState, targetLabel, humanize,
} from './judgesLogic'

// Rules: when a judge (or collection) version runs on live traffic. Rust samples, caps and previews; this page edits the fields,
// shows the preview BEFORE a rule can be enabled, and calls enable / disable / resume.

const PRIVACY_FALLBACK = 'Enabling sends the judged run\'s question, answer and context, secret-scrubbed, to the judge model named in the judge version.'

/** The live preview of a rule form: no model call, no row written (POST /api/judge-rules/preview). */
export function PreviewPanel({ preview, loading, needs }) {
  return (
    <div className="glass-card p-3 space-y-1" data-testid="rule-preview" aria-live="polite">
      <h4 className="text-xs font-semibold text-gray-200">Preview before enabling</h4>
      {loading ? <p className="text-xs text-gray-500">Estimating...</p> : null}
      {!loading && !preview ? <p className="text-xs text-gray-500" data-testid="rule-preview-wait">{needs}</p> : null}
      {preview ? (
        <>
          {previewLines(preview).map((l, i) => <p key={i} className="text-xs text-gray-300">{l}</p>)}
          {previewErrors(preview).length ? <ul className="text-xs text-red-300 list-disc pl-4">{previewErrors(preview).map((e, i) => <li key={i}>{e}</li>)}</ul> : null}
          <p className="cc-text-meta text-amber-200" data-testid="rule-privacy">{preview.privacy_statement || PRIVACY_FALLBACK}</p>
        </>
      ) : null}
    </div>
  )
}

export function RuleEditor({ schema, rule, judges, collections, onSaved, onClose, send = jsend, get = jget }) {
  const o = optionsFrom(schema)
  const write = canWrite(schema)
  const initial = rule ? formFromRule(rule) : blankRule(schema)
  const [form, setForm] = useState(initial)
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState(null)
  const [pLoading, setPLoading] = useState(false)
  const dirty = isDirty(initial, form)
  useUnsavedChanges(dirty)
  const versions = useTargetVersions(form.target_kind, form.target_id, get)
  const set = (k) => (v) => setForm({ ...form, [k]: v })
  const targets = (form.target_kind === 'collection' ? collections : judges).filter((x) => x.status !== 'archived')
  const targetRows = targets.map((x) => ({ value: x.judge_id || x.collection_id, label: x.name }))
  const versionRows = versions.map((v) => ({ value: String(v), label: `v${v}` }))
  const st = rule ? ruleState(rule) : { kind: 'off' }
  const acts = rule ? ruleActions(rule, schema) : { enable: false, disable: false, resume: false }

  // live preview, 400 ms after the last edit; never a model call
  const key = JSON.stringify(previewBody(form))
  const seq = useRef(0)
  useEffect(() => {
    const body = previewBody(form)
    if (!body) { setPreview(null); setPLoading(false); return undefined }
    const n = ++seq.current
    setPLoading(true)
    const t = setTimeout(() => {
      send('POST', '/api/judge-rules/preview', body).then((r) => { if (n === seq.current) { setPreview(r.ok ? r.data : null); setPLoading(false); if (!r.ok) setErrs(errorLines(r.data)) } })
    }, 400)
    return () => clearTimeout(t)
  }, [key]) // eslint-disable-line react-hooks/exhaustive-deps

  const body = () => ruleBody(form)
  const save = async () => {
    setBusy(true); setErrs([])
    const r = rule ? await send('PATCH', `/api/judge-rules/${encodeURIComponent(rule.rule_id)}`, { rev: rule.rev, ...body() }) : await send('POST', '/api/judge-rules', body())
    setBusy(false)
    if (r.ok) onSaved(r.data.rule); else setErrs(errorLines(r.data))
  }
  const act = async (a) => {
    setBusy(true); setErrs([])
    const r = await send('POST', `/api/judge-rules/${encodeURIComponent(rule.rule_id)}/${a}`, {})
    setBusy(false)
    if (r.ok) onSaved(r.data.rule); else setErrs(errorLines(r.data))
  }
  const noCap = capMissing(form)
  const previewOk = !!preview && !previewErrors(preview).length
  return (
    <aside className="glass-card p-4 space-y-3" data-testid="rule-editor">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-gray-100">{rule ? `Rule: ${rule.name}` : 'New rule'}{rule ? <span className={`ml-2 text-xs ${STATE_TONE[st.kind]}`}>{st.label}</span> : null}</h3>
        <button type="button" className={BTN} onClick={onClose}>Close</button>
      </div>
      <div className="flex flex-wrap gap-4">
        <Field label="Name" htmlFor="rule-name"><input id="rule-name" className={`${INPUT} w-56`} value={form.name} disabled={!write} onChange={(e) => set('name')(e.target.value)} /></Field>
        <Field label="Scope" htmlFor="rule-scope" hint="Org and department scope need an org admin."><Select id="rule-scope" value={form.scope_kind} rows={o.scopes} disabled={!write} onChange={set('scope_kind')} /></Field>
        {form.scope_kind === 'application' || form.scope_kind === 'agent' ? <Field label={`${form.scope_kind} id`} htmlFor="rule-scope-id"><input id="rule-scope-id" className={`${INPUT} w-48`} value={form.scope_id} disabled={!write} onChange={(e) => set('scope_id')(e.target.value)} /></Field> : null}
        <Field label="Trigger" htmlFor="rule-trigger"><Select id="rule-trigger" value={form.trigger} rows={o.triggers} disabled={!write} onChange={set('trigger')} /></Field>
      </div>
      <div className="flex flex-wrap gap-4">
        <Field label="Runs" htmlFor="rule-target-kind"><Select id="rule-target-kind" value={form.target_kind} rows={o.targetKinds} disabled={!write} onChange={(v) => setForm({ ...form, target_kind: v, target_id: '', target_version: '' })} /></Field>
        <Field label={form.target_kind === 'collection' ? 'Collection' : 'Judge'} htmlFor="rule-target"><Select id="rule-target" value={form.target_id} rows={targetRows} blank="choose" disabled={!write} onChange={(v) => setForm({ ...form, target_id: v, target_version: '' })} /></Field>
        <Field label="Pinned version" htmlFor="rule-version" hint="Only published versions can be pinned."><Select id="rule-version" value={form.target_version} rows={versionRows} blank="choose" disabled={!write} onChange={set('target_version')} /></Field>
      </div>
      <div className="flex flex-wrap gap-4">
        <Field label="Sample, % of eligible runs" htmlFor="rule-sample" hint={schema && schema.limits ? `0 to ${schema.limits.max_sample_pct}. Above ${schema.limits.sampling_ceiling_pct}% needs a cheap preview.` : ''}>
          <input id="rule-sample" type="number" min="0" max="100" step="any" className={`${INPUT} w-24`} value={form.sample_pct} disabled={!write} onChange={(e) => set('sample_pct')(e.target.value)} />
        </Field>
        <Field label="Daily cap, USD (required)" htmlFor="rule-cap" hint={defaultCap(schema) != null ? `Default: ${fmtUsd(defaultCap(schema))} a day. The rule pauses when it reaches the cap.` : 'The rule pauses when it reaches the cap.'}>
          <input id="rule-cap" type="number" min="0" step="any" required aria-required="true" className={`${INPUT} w-24`} value={form.daily_cap_usd} disabled={!write} placeholder={defaultCap(schema) != null ? String(defaultCap(schema)) : ''} onChange={(e) => set('daily_cap_usd')(e.target.value)} />
        </Field>
        <Field label="Priority" htmlFor="rule-priority" hint="Higher wins when two rules match one run and judge."><input id="rule-priority" type="number" step="1" className={`${INPUT} w-20`} value={form.priority} disabled={!write} onChange={(e) => set('priority')(e.target.value)} /></Field>
      </div>
      <fieldset className="space-y-2" data-testid="rule-filters">
        <legend className="text-xs text-gray-300">Filters (empty means all)</legend>
        {o.filterFields.map((f) => (
          <ChipInput key={f.value} id={`rule-filter-${f.value}`} label={humanize(f.value)} value={form.filters[f.value] || []} disabled={!write}
            onChange={(v) => setForm({ ...form, filters: { ...form.filters, [f.value]: v } })} />
        ))}
      </fieldset>
      <PreviewPanel preview={preview} loading={pLoading} needs="Pick a judge or collection version and a sample to see what this rule would do." />
      <ErrorList lines={errs} />
      <div className="flex flex-wrap items-center gap-2">
        {write ? <button type="button" className={BTN_MAIN} disabled={busy || !dirty || noCap || !form.name.trim()} onClick={save} title={noCap ? 'A daily cap is required' : ''} data-testid="rule-save">{rule ? 'Save changes' : 'Create rule (off)'}</button> : null}
        {acts.enable ? <button type="button" className={BTN_MAIN} disabled={busy || dirty || !previewOk} title={dirty ? 'Save first' : !previewOk ? 'Needs a preview' : ''} onClick={() => act('enable')} data-testid="rule-enable">Enable</button> : null}
        {acts.disable ? <button type="button" className={BTN} disabled={busy} onClick={() => act('disable')} data-testid="rule-disable">Disable</button> : null}
        {acts.resume ? <button type="button" className={BTN_MAIN} disabled={busy || dirty} onClick={() => act('resume')} data-testid="rule-resume">Resume</button> : null}
        {dirty ? <Pill tone="text-amber-300">unsaved changes</Pill> : null}
      </div>
      {noCap && write ? <p className="cc-text-meta text-amber-300" data-testid="rule-cap-required">A daily cap is required before this rule can be saved.</p> : null}
    </aside>
  )
}

export function RulesView({ schema, rules, judges, collections, selected, onSelect, onChanged, send = jsend, get = jget }) {
  const write = canWrite(schema)
  const current = selected && selected !== 'new' ? rules.find((r) => r.rule_id === selected) : null
  if (!rules.length && selected !== 'new') {
    return <EmptyState testid="rules-empty" title="No rules yet" body={write ? 'A rule says which live runs a judge scores, how many, and the most it may spend a day.' : 'Ask a workspace admin to create a rule.'}
      action={write ? { label: 'Create a rule', onClick: () => onSelect('new') } : null} />
  }
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,34rem)]">
      <div className="space-y-2">
        <div className="flex justify-end">{write ? <button type="button" className={BTN_MAIN} onClick={() => onSelect('new')} data-testid="rule-new">New rule</button> : null}</div>
        <table className="w-full" data-testid="rules-table">
          <thead><tr><Th>Name</Th><Th>Runs</Th><Th>Scope</Th><Th>Sample</Th><Th>Filters</Th><Th>Today / cap</Th><Th>State</Th><Th><span className="sr-only">Open</span></Th></tr></thead>
          <tbody>{rules.map((r) => {
            const st = ruleState(r)
            return (
              <tr key={r.rule_id} className="border-t border-cc-border" data-testid="rule-row">
                <Td className="text-gray-100">{r.name}</Td><Td>{targetLabel(r)}</Td><Td>{r.scope_kind}</Td><Td>{`${r.sample_pct}%`}</Td>
                <Td>{filterSummary(r.filters, schema)}</Td><Td>{`${fmtUsd(r.today_spend_usd)} / ${fmtUsd(r.daily_cap_usd)}`}</Td>
                <Td className={STATE_TONE[st.kind]}>{st.label}</Td>
                <Td><button type="button" className={BTN} onClick={() => onSelect(r.rule_id)}>Open</button></Td>
              </tr>)
          })}</tbody>
        </table>
      </div>
      <div>
        {selected === 'new' || current ? (
          <RuleEditor key={selected} schema={schema} rule={current} judges={judges} collections={collections} send={send} get={get}
            onClose={() => onSelect('')} onSaved={(r) => { onChanged(); onSelect(r ? r.rule_id : '') }} />
        ) : null}
      </div>
    </div>
  )
}

export default function RulesPage() {
  const [sq, reloadSchema] = useJudgeSchema()
  const [rq, reloadRules] = useLoad(() => jget('/api/judge-rules'), [])
  const [jq, reloadJudges] = useLoad(() => jget('/api/judges'), [])
  const [cq, reloadColl] = useLoad(() => jget('/api/judge-collections'), [])
  const [selected, setSelected] = useState('')
  const q = { loading: sq.loading || rq.loading || jq.loading || cq.loading, error: sq.error || rq.error || jq.error || cq.error }
  const retry = () => { reloadSchema(); reloadRules(); reloadJudges(); reloadColl() }
  return (
    <PageShell title="Rules" intro="When a judge runs on live traffic: which runs, how many, and a daily spend cap." schema={sq.data} testid="rules-page">
      <LoadState q={q} onRetry={retry}>
        {sq.data && rq.data && jq.data && cq.data ? (
          <RulesView schema={sq.data} rules={rq.data.rules || []} judges={jq.data.judges || []} collections={cq.data.collections || []}
            selected={selected} onSelect={setSelected} onChanged={reloadRules} />
        ) : null}
      </LoadState>
    </PageShell>
  )
}
