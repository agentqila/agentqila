import React, { useEffect, useMemo, useRef, useState } from 'react'
import { DISCARD_UPSTREAM } from '../../ds/confirmWords'
import { askConfirm } from './askConfirm'
import InfoTip from './InfoTip'
import ConfirmDialog from './ConfirmDialog'
import useDraftValidation from './useDraftValidation'
import useUnsavedChanges from './useUnsavedChanges'
import { revisionGate } from '../../ds/requestRevision'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import { useStore } from '../../store'
import {
  ROW_FIELDS, DOC, NO_CONFIG, NEEDS_CONFIG, CODEX_NOTE, FIRST_SAVE_NOTE, NO_CREDENTIALS, timeoutKeys, familyRows, defaultForRows, pathsRows, rowSuggestions,
  formFromRow, rowFromForm, withRow, withoutRow, rowList, diffView, saveBlock, issueSentence, idProblem,
  testView, uncoveredFamilies, sendError, refusalText, providerRows, pendingLine, PROVIDER_RESTART,
} from '../../ds/upstreamsEditor'
import { EnumSelect, MultiChoice, Tokens } from './ChoiceInputs'
import { hasOptions } from '../../ds/enumOptions'

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const INPUT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let out = null
  try { out = await r.json() } catch { out = null }
  return { status: r.status, ok: r.ok, body: out || {} }
}

function Field({ f, form, set, options }) {
  const id = `up-f-${f.key}`
  const desc = `${id}-help upstreams-validation`
  const v = form[f.key]
  let input
  let group = false
  if (f.kind === 'select' && hasOptions(options, f.opt)) {
    input = <EnumSelect id={id} value={v} rows={familyRows(options, v)} describedBy={desc} onChange={(x) => set(f.key, x)} />
  } else if (f.kind === 'multi' && hasOptions(options, f.opt)) {
    group = true
    input = <MultiChoice id={id} legend={f.label} rows={f.opt === 'paths' ? pathsRows(options, v) : defaultForRows(options, form.family, v)} value={v} describedBy={desc} onChange={(x) => set(f.key, x)} />
  } else if (f.kind === 'toggle') {
    input = (
      <label className="inline-flex items-center gap-2 text-xs text-gray-200">
        <input id={id} type="checkbox" checked={!!v} aria-describedby={desc} onChange={(e) => set(f.key, e.target.checked)} />{v ? 'On' : 'Off'}
      </label>)
  } else if (f.kind === 'tokens' || f.kind === 'multi') {
    input = <Tokens id={id} value={v} describedBy={desc} onChange={(x) => set(f.key, x)} />
  } else if (f.kind === 'timeouts') {
    const keys = [...timeoutKeys(options), ...Object.keys(v).filter((k) => !timeoutKeys(options).includes(k))]
    input = (
      <span className="flex flex-wrap gap-2">
        {keys.map((k, n) => {
          const known = timeoutKeys(options).includes(k)
          return (
            <label key={k} className="text-xs text-gray-300 inline-flex items-center gap-1">{k}{known ? '' : ' (not a known option)'}
              <input id={n === 0 ? id : `${id}-${k}`} className={`${INPUT} w-20`} type="number" min="0" step="any" max={options.timeout_max || undefined}
                value={v[k] === undefined ? '' : v[k]} aria-describedby={desc} onChange={(e) => set('timeouts', { ...v, [k]: e.target.value })} />
            </label>)
        })}
      </span>)
  } else {
    const sug = rowSuggestions(f, options, form.family)
    input = (
      <>
        <input id={id} className={INPUT} value={v} aria-describedby={desc} list={sug.length ? `${id}-suggest` : undefined} onChange={(e) => set(f.key, e.target.value)} />
        {sug.length ? <datalist id={`${id}-suggest`}>{sug.map((x) => <option key={x} value={x} />)}</datalist> : null}
      </>)
  }
  return (
    <div className="space-y-0.5" data-testid={`upstreams-field-${f.key}`}>
      {group ? null : <label htmlFor={id} className="block text-xs text-gray-300">{f.label}</label>}
      {f.help ? <InfoTip label={`About ${f.label}`} testid={`upstreams-help-${f.key}`}>{f.help} See {DOC}.</InfoTip> : null}
      {input}
      <span id={`${id}-help`} className="sr-only">{f.help} See {DOC}.</span>
    </div>
  )
}

/* One connection test result (a row, or the draft of the form). */
function TestResult({ id, t, current }) {
  if (!t) return null
  if (t.input !== undefined && t.input !== current) return <p className="cc-text-meta text-amber-200">This connection test belongs to an earlier draft. Test the current configuration again.</p>
  if (t.busy) return <p className="text-xs text-gray-400" role="status">Testing {id}…</p>
  if (t.error) return <p className="text-xs text-amber-300" role="status">Test of {id}: {t.error}</p>
  const v = testView(t.result)
  return (
    <div role="status" data-testid={`upstreams-test-${id}`} className="space-y-0.5">
      <table className="text-xs text-gray-300"><tbody>{v.map(([k, val, why]) => (
        <tr key={k}><th scope="row" className="text-left text-gray-500 font-normal pr-3">{k}</th><td className="font-mono pr-3">{val}</td><td className="text-gray-400">{why}</td></tr>))}
      </tbody></table>
      <p className="text-xs text-gray-400">{NO_CREDENTIALS}</p>
    </div>)
}

function useTests(initialTests) {
  const [tests, setTests] = useState(initialTests || {})  // id -> {busy, result, error, input}
  const gates = useRef({})
  const run = async (id, row, input) => {
    const gate = gates.current[id] ||= revisionGate()
    const revision = gate.next()
    setTests(t => ({ ...t, [id]: { busy: true, input } }))
    try {
      const r = await send('POST', '/api/connect/upstreams/test', row ? { row } : { id })
      if (gate.current(revision)) setTests(t => ({ ...t, [id]: r.ok ? { result: r.body, input } : { error: sendError(r.status, r.body, row ? [row] : []), input } }))
    } catch {
      if (gate.current(revision)) setTests(t => ({ ...t, [id]: { error: 'The dashboard did not answer.', input } }))
    }
  }
  return [tests, run]
}

/* The provider (upstream row) form: the id first for a new provider (its rules shown only on error), the fields, live
   validation, the diff, Save / Cancel, Test this row, and Delete inside. Used by the Providers section and from a
   client's edit view (Edit provider / Add provider). `onSaved(id, label)` after a save (id) or a delete (null);
   `onClose()` after Cancel (the unsaved-changes guard asks first). `frozen` (tests): no live validation calls. */
export function ProviderForm({ cfg, start, canConfig, onSaved, onClose, frozen = false, initialValidation = null, initialTests = null }) {
  const [editing, setEditing] = useState(start)  // {id, isNew, form}
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const [confirm, setConfirm] = useState(null)
  const [tests, runTest] = useTests(initialTests)
  const content = (cfg && cfg.content) || null
  const options = (cfg && cfg.options) || {}
  const taken = rowList(cfg).map((r) => r.id)
  const id = editing.id
  const candidate = useMemo(() => withRow(content, id, rowFromForm({ ...editing.form, id })), [editing, cfg])  // eslint-disable-line react-hooks/exhaustive-deps
  const candRows = candidate ? candidate.upstreams : []
  const diff = diffView(content, candidate, id)
  const validation = useDraftValidation(JSON.stringify(candidate), async table => {
    const r = await send('POST', '/api/connect/upstreams/validate', { table })
    return r.ok ? r.body : { ok: false, issues: [{ code: r.body.error || 'refused' }] }
  }, initialValidation, frozen)
  const dirty = !!diff.changed
  useUnsavedChanges(dirty || saving)
  const envInUse = !!(cfg && cfg.env_file_in_use)
  const idErr = editing.isNew && id ? idProblem(id, taken) : ''
  const block = editing.isNew && (!id || idErr) ? (idErr || 'Enter an id for the provider')
    : saveBlock({ canConfig, envFileInUse: envInUse, validation, saving, changed: dirty })
  const set = (k, v) => setEditing((e) => ({ ...e, form: { ...e.form, [k]: v } }))
  const uncovered = uncoveredFamilies(candidate, options.default_for)
  const formKey = `form:${id}`
  const formInput = JSON.stringify(rowFromForm(editing.form))

  const put = async (table, label, savedId) => {
    const r = await send('PUT', '/api/connect/upstreams/config', { table, expected_version: cfg ? cfg.version : null })
    if (!r.ok) throw new Error(sendError(r.status, r.body, table ? table.upstreams : []))
    onSaved(savedId, label)
    return r.body
  }
  const save = async () => {
    setSaving(true); setNotice('')
    try { await put(candidate, `Saved ${id}`, id) } catch (e) { setNotice(String(e.message || e)); setSaving(false) }
  }
  const cancel = async () => { if (!dirty || await askConfirm(DISCARD_UPSTREAM)) onClose() }
  const del = () => {
    const next = withoutRow(content, id)
    setConfirm(next
      ? { title: `Delete provider ${id}?`, body: `Requests routed to ${id} are refused after the next proxy restart (a client sending to it, or its default families). The previous file is kept as a backup.`, label: 'Delete', danger: true, run: () => put(next, `Deleted ${id}`, null) }
      : { title: 'Remove the providers table?', body: `${id} is the last provider. Removing the table turns routed mode off at the next proxy restart: every request then goes to the one global provider. The file is kept as a backup.`, label: 'Remove the table', danger: true, run: () => put(null, 'Removed the table', null) })
  }

  return (
    <section className="rounded border border-white/10 px-3 py-2 space-y-3" aria-labelledby="upstreams-form-h" data-testid="upstreams-form">
      <h3 id="upstreams-form-h" className="text-sm text-gray-200">{editing.isNew ? 'Add provider' : <>Edit provider <span className="font-mono">{id}</span></>}</h3>
      {editing.isNew ? (
        <div className="space-y-0.5" data-testid="upstreams-field-id">
          <label htmlFor="up-f-id" className="block text-xs text-gray-300">Provider id</label>
          <input id="up-f-id" className={INPUT} value={id} aria-invalid={idErr ? 'true' : undefined} aria-describedby={idErr ? 'up-f-id-err' : undefined}
            onChange={(e) => setEditing((x) => ({ ...x, id: e.target.value.trim() }))} />
          {idErr ? <p id="up-f-id-err" className="text-xs text-amber-300" data-testid="upstreams-id-error">{idErr}.</p> : null}
        </div>) : null}
      <fieldset disabled={saving} className="grid gap-3 md:grid-cols-2">
        {ROW_FIELDS.map((f) => {
          let account = editing.form.provider === 'chatgpt'
          try { account ||= new URL(editing.form.base).hostname === 'chatgpt.com' } catch { /* incomplete URL */ }
          if (f.accountOnly && !account) return null
          const locked = account && ['key_env', 'refs'].includes(f.key)
            && !editing.form.key_env && !editing.form.refs.length
          return <fieldset key={f.key} disabled={locked}>
            <Field f={f} form={editing.form} set={set} options={options} />
            {locked ? <p className="text-xs text-gray-400">Uses Codex client sign-in. No install key or named references.</p> : null}
          </fieldset>
        })}
      </fieldset>
      <div id="upstreams-validation" role="status" aria-live="polite" className="text-xs" data-testid="upstreams-validation">
        {!validation ? <span className="text-gray-400">Checking with the validator…</span>
          : validation.ok ? <span className="text-gray-200">Valid: the validator accepts this table.</span>
            : <ul className="text-amber-300 space-y-0.5">{(validation.issues || []).map((i, n) => <li key={n}>{`Not valid: ${issueSentence(i, candRows)}`}</li>)}</ul>}
        {validation && validation.ok ? (validation.rows || []).filter((x) => x.id === id && x.refusal).map((x) => <p key={x.id} className="text-amber-300">Valid, but {refusalText(x.refusal)}.</p>) : null}
      </div>
      {uncovered.length ? <p className="text-xs text-amber-300" data-testid="upstreams-uncovered">In routed mode, requests of {uncovered.join(', ')} have no default row and are refused unless a client profile names an upstream.</p> : null}
      <div className="grid gap-2 md:grid-cols-2" data-testid="upstreams-diff">
        <div><p className="text-xs text-gray-400">Before</p><pre className="text-xs font-mono text-gray-300 whitespace-pre-wrap">{diff.old}</pre></div>
        <div><p className="text-xs text-gray-400">After</p><pre className="text-xs font-mono text-gray-200 whitespace-pre-wrap">{diff.new}</pre></div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={BTN} disabled={!!block} aria-describedby="upstreams-save-why" onClick={save} data-testid="upstreams-save">{saving ? 'Saving…' : 'Save'}</button>
        <button type="button" className={BTN} onClick={cancel} disabled={saving} data-testid="upstreams-cancel">Cancel</button>
        <button type="button" className={BTN} disabled={!validation || !validation.ok || !!(tests[formKey] && tests[formKey].busy)}
          onClick={() => runTest(formKey, rowFromForm(editing.form), formInput)}>Test this row before saving</button>
        {!editing.isNew ? <button type="button" className={BTN} disabled={saving || envInUse || !canConfig} onClick={del} data-testid="upstreams-delete">Delete</button> : null}
        <span id="upstreams-save-why" className="text-xs text-gray-400">{block ? `Save is off: ${block}.` : `Ready to save. ${PROVIDER_RESTART}`}</span>
      </div>
      {tests[formKey] ? <TestResult id={formKey} t={tests[formKey]} current={formInput} /> : null}
      {notice ? <p className="text-xs text-amber-300" role="status">{notice}</p> : null}
      {confirm ? (
        <ConfirmDialog title={confirm.title} body={confirm.body} confirmLabel={confirm.label} danger={!!confirm.danger}
          onConfirm={confirm.run} onClose={() => setConfirm(null)} />
      ) : null}
    </section>
  )
}

/* Manage providers (plan 2026-11-12, revised): the providers are shared rows of upstreams.json and each client sends to
   one of them (its Sends to cell). This panel, closed by default, lists ALL providers compactly (no table): provider,
   host, on/off and health, the run state, Used by, and Edit / Test connection; Add provider on top. It is how a provider
   no client uses yet is enabled or edited. `routing` (GET /api/connect/routing) and `clients` (routing rows) give the
   running state and Used by. `rev` reloads; `onChange()` after a save; `onConfig(cfg)`; `onEditing(bool)`.
   `initial` (tests): {config, validation, editing, tests, open}. */
export default function UpstreamsEditor({ initial = null, routing = null, clients = [], rev = 0, onChange = null, onConfig = null, onEditing = null }) {
  const role = useStore((s) => (s.user ? s.user.role : null))
  const perms = useStore((s) => s.permissions)
  const canConfig = Array.isArray(perms) ? perms.includes('config') : role === 'admin'
  const [cfg, setCfg] = useState(initial ? initial.config : null)
  const [error, setError] = useState('')
  const [editing, setEditing] = useState(initial && initial.editing ? initial.editing : null)  // {id, isNew, form}
  const [shown, setShown] = useState(!!(initial && (initial.open || initial.editing)))
  const [notice, setNotice] = useState('')
  const [tests, runTest] = useTests(initial ? initial.tests : null)

  const load = () => {
    fetchJson('/api/connect/upstreams/config').then((x) => { setCfg(x); setError('') }, (e) => setError(String(e.message || e)))
  }
  useEffect(() => { if (!initial && canConfig) load() }, [initial, canConfig, rev])  // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (onConfig && cfg) onConfig(cfg) }, [cfg])  // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (onEditing) onEditing(!!editing) }, [editing])  // eslint-disable-line react-hooks/exhaustive-deps

  const r = routing || { mode: 'unknown' }
  const rows = providerRows({ cfg: canConfig ? cfg : null, routing: r, clients })
  const pending = pendingLine(rows)
  const envInUse = !!(cfg && cfg.env_file_in_use)
  const options = (cfg && cfg.options) || {}
  const writeBlock = !canConfig ? 'Needs the config privilege (admin role)' : envInUse ? 'CC_UPSTREAMS_FILE is set: edit that file' : !cfg ? 'The saved providers are not loaded' : ''
  const open = (e) => { setNotice(''); setEditing(e) }
  const onSaved = (_id, label) => { setEditing(null); setNotice(`${label}. ${PROVIDER_RESTART}`); if (!initial) load(); if (onChange) onChange() }
  const toggle = () => { if (shown && editing) return; setShown((s) => !s) }

  return (
    <section className="space-y-2" aria-label="Providers" data-testid="upstreams-editor" data-mode={r.mode} data-open={shown ? 'true' : 'false'}>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className="px-2 py-1 rounded border border-white/10 text-gray-300 text-xs hover:bg-white/5" aria-expanded={shown}
          aria-controls="providers-panel" onClick={toggle} title={shown && editing ? 'Save or cancel the provider first' : undefined} data-testid="providers-manage">
          {shown ? 'Hide providers' : 'Manage providers'}</button>
        {pending && !shown ? <span className="text-xs text-gray-400" data-testid="upstreams-pending-hint">{pending}</span> : null}
      </div>
      {shown ? (
        <div id="providers-panel" className="rounded border border-white/10 px-3 py-2 space-y-2" data-testid="providers-panel">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm text-gray-200">Providers</h3>
            {canConfig ? <button type="button" className={`${BTN} ml-auto`} disabled={!!editing || !!writeBlock} title={writeBlock || undefined}
              onClick={() => open({ id: '', isNew: true, form: formFromRow({}, options) })} data-testid="upstreams-add">Add provider</button> : null}
          </div>
          {r.mode === 'single' && !rows.length ? (
            <p className="text-xs text-gray-300" data-testid="upstreams-single">Every request goes to one provider: <span className="font-mono">{(r.single && r.single.host) || '—'}</span>.</p>) : null}
          {error ? <p className="text-xs text-amber-300">{NO_CONFIG} ({error}).</p> : null}
          {canConfig && !cfg && !error ? <p className="text-xs text-gray-400">Loading the saved providers…</p> : null}
          {cfg && (cfg.file_issues || []).length ? (
            <div className="text-xs text-amber-300" role="alert">The saved file is refused: {cfg.file_issues.map((i) => issueSentence(i, [])).join(' ')} A save replaces it (the old file is kept as a backup).</div>
          ) : null}
          <ul className="space-y-1" data-testid="upstreams-list">{rows.map((p) => (
            <li key={p.id} className="border-t border-white/5 pt-1 text-xs text-gray-300" data-testid={`upstreams-row-${p.id}`} data-state={p.state.key}>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span className="font-mono text-gray-200">{p.id}</span>
                <span className="font-mono">{p.host}</span>
                <span>{p.status}</span>
                <span className={p.state.key === 'running' || p.state.key === 'off' ? 'text-gray-500' : 'text-amber-300'} data-testid={`upstreams-state-${p.id}`}>{p.state.text}</span>
                <span className="text-gray-400">Used by: <span data-testid={`upstreams-usedby-${p.id}`}>{p.usedBy}</span></span>
                <span className="ml-auto space-x-2 whitespace-nowrap">
                  {canConfig && p.saved ? <button type="button" className={BTN} disabled={!!editing || !!writeBlock} title={writeBlock || undefined}
                    onClick={() => open({ id: p.id, isNew: false, form: formFromRow(p.saved.row, options) })} data-testid={`upstreams-edit-${p.id}`}>Edit</button> : null}
                  {canConfig && p.saved ? <button type="button" className={BTN} disabled={!!(tests[p.id] && tests[p.id].busy)} onClick={() => runTest(p.id, null, cfg ? cfg.version : undefined)} data-testid={`upstreams-test-run-${p.id}`}>Test connection</button> : null}
                </span>
              </div>
              {tests[p.id] ? <TestResult id={p.id} t={tests[p.id]} current={cfg ? cfg.version : undefined} /> : null}
            </li>))}
          </ul>
          {pending ? <p className="text-xs text-gray-300" role="status" data-testid="upstreams-pending">{pending}</p> : null}
          {notice ? <p className="text-xs text-gray-200" role="status" data-testid="upstreams-notice">{notice}</p> : null}
          {editing ? (
            <ProviderForm key={`${editing.id}:${editing.isNew}`} cfg={cfg} start={editing} canConfig={canConfig} frozen={!!initial}
              initialValidation={initial ? initial.validation : null} initialTests={initial ? initial.tests : null}
              onSaved={onSaved} onClose={() => setEditing(null)} />
          ) : null}
          <p className="text-xs text-gray-500" data-testid="upstreams-info">
            {!canConfig ? `${NEEDS_CONFIG} ` : ''}
            {envInUse ? `CC_UPSTREAMS_FILE (${cfg.file_name || 'file'}) is set, so that file is in force and this page edits nothing (you can still test its rows). ` : ''}
            {cfg && !cfg.exists && !envInUse ? `${FIRST_SAVE_NOTE} ` : ''}
            {cfg && cfg.sandbox ? 'CC_SANDBOX=1: http:// rows on 127.0.0.1 or localhost are accepted and testable here (loopback only). ' : ''}
            Provider changes apply when the proxy restarts. <span data-testid="upstreams-codex-note">{CODEX_NOTE}</span>
          </p>
        </div>
      ) : null}
    </section>
  )
}
