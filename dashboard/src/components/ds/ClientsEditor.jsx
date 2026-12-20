import React, { useEffect, useMemo, useState } from 'react'
import { DISCARD_CLIENT } from '../../ds/confirmWords'
import { askConfirm } from './askConfirm'
import InfoTip from './InfoTip'
import ConfirmDialog from './ConfirmDialog'
import Collapsible from './Collapsible'
import useDraftValidation from './useDraftValidation'
import useUnsavedChanges from './useUnsavedChanges'
import { ProviderForm } from './UpstreamsEditor'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import { useStore } from '../../store'
import { CAPTURE_HELP, CAPTURE_SEALED } from '../../ds/workflowCapture'
import { EnumSelect, MultiChoice, Tokens } from './ChoiceInputs'
import { hasOptions } from '../../ds/enumOptions'
import { lastRequest } from '../../ds/routing'
import { formFromRow, PROVIDER_RESTART, sendsTo } from '../../ds/upstreamsEditor'
import {
  DOC, NO_CONFIG, formFromProfile, profileFromForm, withProfile, withoutProfile,
  profileList, profileLabel, diffView, saveBlock, issueSentence, idProblem, fieldRows, routeRows, suggestions, upstreamRows, authMode, authRows,
  protectionRows, captureRows, proxyAfterSave, impactNote, DELETE_NOTE,
  PROTECTION_FIELDS, PROTECTION_NOTE, protectionImpact, protectionSources,
  groupFields, advancedChanges, settingsSummary, fileLine, NEW_PROFILE, afterProviderSave,
} from '../../ds/clientsEditor'

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const LINK = 'text-xs text-cyan-300 hover:underline disabled:opacity-50 disabled:cursor-not-allowed disabled:no-underline'
const INPUT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'
const DOT = { Active: 'bg-green-400', Idle: 'bg-gray-400', 'Never used': 'bg-gray-600' }

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let out = null
  try { out = await r.json() } catch { out = null }
  return { status: r.status, ok: r.ok, body: out || {} }
}

function Field({ f, form, set, isDefault, cfg, selfId, after = null }) {
  if (f.match && isDefault) return null
  const id = `cl-f-${f.key}`
  const desc = `${id}-help clients-validation`
  const v = form[f.key]
  const options = (cfg && cfg.options) || {}
  let input
  let group = false
  if (f.kind === 'select' && hasOptions(options, f.opt)) {
    input = <EnumSelect id={id} value={v} rows={fieldRows(f, options, v)} numeric={!!f.numeric} describedBy={desc} onChange={(x) => set(f.key, x)} />
  } else if (f.kind === 'multi' && hasOptions(options, f.opt)) {
    group = true
    input = <MultiChoice id={id} legend={f.label} rows={routeRows(options, v)} value={v} describedBy={desc} onChange={(x) => set(f.key, x)}
      custom={{ label: 'Add a custom route', suggestions: [] }} />
  } else if (f.kind === 'toggle') {
    input = (
      <label className="inline-flex items-center gap-2 text-xs text-gray-200">
        <input id={id} type="checkbox" checked={!!v} aria-describedby={desc} onChange={(e) => set(f.key, e.target.checked)} />
        {v ? 'On' : 'Off'}
      </label>)
  } else if (f.kind === 'upstream') {
    input = <EnumSelect id={id} value={v || ''} rows={upstreamRows(cfg && cfg.upstreams, v)} describedBy={desc} onChange={(x) => set(f.key, x)} />
  } else if (f.kind === 'auth' && hasOptions(options, 'auth')) {
    const mode = authMode(v)
    input = (
      <span className="inline-flex flex-wrap items-start gap-1">
        <EnumSelect id={id} value={mode} rows={authRows(options, v)} describedBy={desc}
          onChange={(m) => set(f.key, m === 'ref' ? (mode === 'ref' ? v : options.auth_ref_prefix) : m)} />
        {mode === 'ref' ? <input id={`${id}-ref`} className={INPUT} aria-label="Reference name" aria-describedby={desc}
          value={String(v).slice(String(options.auth_ref_prefix || 'ref:').length)} onChange={(e) => set(f.key, `${options.auth_ref_prefix || 'ref:'}${e.target.value}`)} /> : null}
      </span>)
  } else if (f.kind === 'tokens' || f.kind === 'multi') {
    input = <Tokens id={id} value={v} describedBy={desc} suggestions={suggestions(f, cfg, selfId)} onChange={(x) => set(f.key, x)} />
  } else {
    // no list from the API (an older native core): free text, the validator still judges it
    input = <input id={id} className={INPUT} value={v} aria-describedby={desc} onChange={(e) => set(f.key, f.numeric && /^\d+$/.test(e.target.value) ? Number(e.target.value) : e.target.value)} />
  }
  const label = f.key === 'upstream' ? 'Sends to' : f.label
  return (
    <div className="space-y-0.5" data-testid={`clients-field-${f.key}`}>
      {group ? null : <label htmlFor={id} className="block text-xs text-gray-300">{label}{f.enforced ? ' (enforced)' : ''}</label>}
      {f.help ? <InfoTip label={`About ${label}`} testid={`clients-help-${f.key}`}>{f.help} See {DOC}.</InfoTip> : null}
      {input}
      {after}
      <span id={`${id}-help`} className="sr-only">{f.help} See {DOC}.</span>
    </div>
  )
}

/* Protection of one profile: Inherit or a stricter value, never a looser one, with where the result comes from. */
function ProtectionFields({ id: profileId, form, set, view, options }) {
  const lines = protectionSources(view, profileId, {
    privacy_mode: form.prot_privacy_mode, content_storage: form.prot_content_storage, debug_logs: form.prot_debug_logs })
  return (
    <div className="md:col-span-2 space-y-2" data-testid="clients-protection">
      <p className="text-xs text-gray-500">{PROTECTION_NOTE}</p>
      <div className="grid gap-3 md:grid-cols-2">
        {PROTECTION_FIELDS.map((p, n) => {
          const id = `cl-prot-${p.key}`
          return (
            <div key={p.key} className="space-y-0.5" data-testid={`clients-protection-${p.key}`}>
              <label htmlFor={id} className="block text-xs text-gray-300">{p.label}</label>
              <EnumSelect id={id} value={form[p.form] || ''} rows={protectionRows(p, options, form[p.form])}
                describedBy={`${id}-help ${id}-src clients-validation`} onChange={(x) => set(p.form, x)} />
              <p id={`${id}-help`} className="text-xs text-gray-500">{p.help}</p>
              <p id={`${id}-src`} className="text-xs text-gray-400" data-testid={`clients-protection-src-${p.key}`}>{lines[n].text}</p>
            </div>)
        })}
        <WorkflowCaptureField form={form} set={set} view={view} profileId={profileId} options={options} />
      </div>
    </div>
  )
}

/* Workflow capture of one profile: off / metadata / content. Content is disabled and explained when the profile (or
   the level it runs under) is Sealed; the Rust loader refuses that combination anyway. */
export function WorkflowCaptureField({ form, set, view, profileId, options }) {
  const eff = view && view.clients && view.clients[profileId] && view.clients[profileId].privacy_mode
  const sealed = form.prot_privacy_mode === 'sealed' || (eff && eff.effective === 'sealed')
  const id = 'cl-prot-workflow_capture'
  return (
    <div className="space-y-0.5" data-testid="clients-protection-workflow_capture">
      <label htmlFor={id} className="block text-xs text-gray-300">Workflow capture</label>
      <InfoTip label="About Workflow capture" testid="clients-help-workflow_capture">{CAPTURE_HELP}</InfoTip>
      <EnumSelect id={id} value={form.prot_workflow_capture || 'off'} rows={captureRows(options, form.prot_workflow_capture, sealed)}
        describedBy={`${id}-help${sealed ? ` ${id}-sealed` : ''}`} onChange={(x) => set('prot_workflow_capture', x)} />
      <span id={`${id}-help`} className="sr-only">{CAPTURE_HELP}</span>
      {sealed ? <p id={`${id}-sealed`} className="text-xs text-amber-300" data-testid="clients-capture-sealed">{CAPTURE_SEALED}</p> : null}
    </div>
  )
}

const TONE = { bad: 'text-red-300', warn: 'text-amber-300', plain: 'text-gray-300' }
function SendsTo({ v }) {
  return (
    <span className={`font-mono ${TONE[v.tone] || TONE.plain}`}>{v.text}
      {v.badge ? <span className="ml-2 rounded border border-amber-400/40 px-1 font-sans text-amber-200" data-testid="sends-badge">{v.badge}</span> : null}
    </span>)
}

function Group({ title, testid, children }) {
  return (
    <fieldset className="space-y-2 rounded border border-white/10 px-3 py-2" data-testid={testid}>
      <legend className="text-xs text-gray-200 px-1">{title}</legend>
      <div className="grid gap-3 md:grid-cols-2">{children}</div>
    </fieldset>
  )
}

/* The Clients section (plan 2026-11-12 clients-routing simplification): ONE table (Client with its status, Last request,
   Sends to, Settings, one Edit button), an Add client button above it, and the edit view below it with three groups:
   Basics, Privacy and Advanced (collapsed). Reset to built-in and Delete live inside the edit view. Next to Sends to,
   Edit provider / Add provider open the provider form in the same panel and come back to the client.
   Props: `effective` (the routing rows), `proxyDown`, `rev` (reload), `onChange()` after a save, `onConfig(cfg)`,
   `onEditing(bool)`. `initial` (tests): {config, validation, editing, protection, upstreams, provider, providerNote}. */
export default function ClientsEditor({ initial = null, effective = null, providers = [], proxyDown = false, rev = 0, onChange = null, onConfig = null, onEditing = null }) {
  const [cfg, setCfg] = useState(initial ? initial.config : null)
  const [error, setError] = useState('')
  const [editing, setEditing] = useState(initial && initial.editing ? initial.editing : null)  // {id, isNew, form}
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const [confirm, setConfirm] = useState(null)  // {title, body, label, danger, run}
  const [protView, setProtView] = useState(initial ? initial.protection || null : null)  // GET /api/settings/protection
  const [upCfg, setUpCfg] = useState(initial ? initial.upstreams || null : null)  // GET /api/connect/upstreams/config
  const [provider, setProvider] = useState(initial ? initial.provider || null : null)  // {id, isNew} while the provider form is open
  const [providerNote, setProviderNote] = useState(initial ? initial.providerNote || '' : '')
  const role = useStore((s) => (s.user ? s.user.role : null))
  const perms = useStore((s) => s.permissions)
  const canConfig = Array.isArray(perms) ? perms.includes('config') : role === 'admin'

  const load = () => {
    fetchJson('/api/connect/clients/config').then((x) => { setCfg(x); setError('') }, (e) => setError(String(e.message || e)))
    fetchJson('/api/settings/protection').then(setProtView, () => setProtView(null))  // no database: values only, no source
  }
  useEffect(() => { if (!initial) load() }, [initial, rev])  // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (onConfig && cfg) onConfig(cfg) }, [cfg])  // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (onEditing) onEditing(!!editing) }, [editing])  // eslint-disable-line react-hooks/exhaustive-deps

  const content = (cfg && cfg.content) || {}
  const rows = profileList(cfg)
  const candidate = useMemo(() => (editing ? withProfile(content, editing.id, profileFromForm(editing.form, editing.id === 'default')) : null),
    [editing, cfg])  // eslint-disable-line react-hooks/exhaustive-deps
  const diff = editing ? diffView(content, candidate, editing.id) : null
  const impact = editing ? impactNote(content, candidate, editing.id, (cfg && cfg.built_in) || undefined) : ''
  const protImpact = editing ? protectionImpact(content, candidate, editing.id) : ''
  const candText = candidate ? JSON.stringify(candidate) : ''

  const validation = useDraftValidation(candText, async table => {
    const r = await send('POST', '/api/connect/clients/validate', { table })
    return r.ok ? r.body : { ok: false, issues: [{ code: r.body.error || 'refused' }] }
  }, initial && initial.validation, !!initial)
  const dirty = !!(diff && diff.changed)
  useUnsavedChanges(dirty || saving)
  const close = () => { setEditing(null); setProvider(null); setProviderNote('') }
  const discard = async () => {
    if (!dirty || await askConfirm(DISCARD_CLIENT)) close()
  }

  const afterSave = (version) => {
    setCfg((c) => ({ ...c, version }))
    setNotice('Saved; the proxy reloads within about a second.')
    load()
    if (onChange) onChange()
    setTimeout(() => {
      fetchJson('/api/connect/routing').then((d) => setNotice(proxyAfterSave(d)), () => setNotice(proxyAfterSave(null)))
    }, 1500)
  }

  const put = async (table) => {
    const r = await send('PUT', '/api/connect/clients/config', { table, expected_version: cfg ? cfg.version : null })
    if (r.status === 422) throw new Error((r.body.issues || []).map(issueSentence).join(' ') || 'The table is not valid.')
    if (r.status === 409 && r.body.error === 'stale') throw new Error('The file changed since this page read it: reload the page and try again.')
    if (!r.ok) throw new Error(r.body.error || `request failed (HTTP ${r.status})`)
    afterSave(r.body.version)
    close()
    return r.body
  }

  const doSave = async () => {
    setSaving(true); setNotice('')
    try { await put(candidate) } catch (e) { setNotice(String(e.message || e)) }
    setSaving(false)
  }
  // A save that newly tightens protection changes what is recorded for that client: confirm it first.
  const save = () => {
    if (!protImpact) return doSave()
    setConfirm({ title: `Tighten protection for ${editing.id}?`, body: protImpact, label: 'Save', run: async () => { await doSave() } })
  }

  const envInUse = !!(cfg && cfg.env_file_in_use)
  const taken = rows.map((r) => r.id)
  const idErr = editing && editing.isNew && editing.id ? idProblem(editing.id, taken) : ''
  const block = editing && editing.isNew && (!editing.id || idErr) ? (idErr || 'Enter an id for the client')
    : saveBlock({ canConfig, envFileInUse: envInUse, validation, saving, changed: !!(diff && diff.changed) })
  const writeBlock = !canConfig ? 'Needs the config privilege (admin role)' : envInUse ? 'CC_CLIENTS_FILE is set: edit that file' : ''
  const set = (k, v) => setEditing((e) => ({ ...e, form: { ...e.form, [k]: v } }))
  const options = (cfg && cfg.options) || {}
  const current = editing ? rows.find((r) => r.id === editing.id && !editing.isNew) : null

  const openProvider = (p) => {
    setProviderNote('')
    if (!initial) fetchJson('/api/connect/upstreams/config').then(setUpCfg, () => setUpCfg(null))
    setProvider(p)
  }
  const providerSaved = (id) => {
    setEditing((e) => (e ? { ...e, form: afterProviderSave(e.form, provider, id) } : e))  // a new provider is preselected in Sends to
    setProvider(null)
    setProviderNote(PROVIDER_RESTART)
    if (!initial) load()
    if (onChange) onChange()
  }
  const upstreamLinks = editing && canConfig ? (
    <span className="flex flex-wrap gap-3" data-testid="clients-provider-links">
      <button type="button" className={LINK} disabled={!editing.form.upstream || !!provider} onClick={() => openProvider({ id: editing.form.upstream, isNew: false })}
        data-testid="clients-edit-provider">Edit provider</button>
      <button type="button" className={LINK} disabled={!!provider} onClick={() => openProvider({ id: '', isNew: true })} data-testid="clients-add-provider">Add provider</button>
    </span>) : null
  const providerStart = provider ? (() => {
    const row = provider.isNew ? null : ((upCfg && upCfg.content && upCfg.content.upstreams) || []).find((r) => r && r.id === provider.id)
    return { id: provider.id, isNew: provider.isNew, form: formFromRow(row || (provider.isNew ? {} : { id: provider.id }), (upCfg && upCfg.options) || {}) }
  })() : null
  const nonDefault = editing ? advancedChanges(editing.form) : 0

  return (
    <div className="space-y-4" data-testid="clients-editor">
      <section className="space-y-2" aria-labelledby="clients-edit-h" data-testid="routing-clients">
        <div className="flex flex-wrap items-center gap-2">
          <h3 id="clients-edit-h" className="text-sm text-gray-200">Clients</h3>
          <button type="button" className={`${BTN} ml-auto`} disabled={!cfg || saving || !!editing || !!writeBlock} title={writeBlock || undefined}
            onClick={() => { setNotice(''); setEditing({ id: '', isNew: true, form: formFromProfile(NEW_PROFILE) }) }} data-testid="clients-add">Add client</button>
        </div>
        {proxyDown ? <p className="text-xs text-amber-300" role="status" data-testid="clients-proxy-down">The proxy is not answering, so activity is unknown. The clients below are the saved settings; the proxy picks them up when it runs again.</p> : null}
        {error ? <p className="text-xs text-amber-300">{NO_CONFIG} ({error}).</p> : null}
        {!cfg && !error ? <p className="text-xs text-gray-400">Loading the clients…</p> : null}
        {!cfg && (effective || []).length ? (
          <ul className="text-xs font-mono text-gray-300">{effective.map((x) => <li key={x.id} data-testid={`routing-client-${x.id}`}>{x.id}</li>)}</ul>) : null}
        {cfg ? (
          <>
            {(cfg.file_issues || []).length ? (
              <div className="text-xs text-amber-300" role="alert">The saved file is refused, so its content is not shown and the previous table stays in force: {cfg.file_issues.map(issueSentence).join(' ')} A save replaces it (the old file is kept as a backup).</div>
            ) : null}
            <div className="overflow-x-auto">
            <table className="text-xs text-gray-300 min-w-full" data-testid="clients-list">
              <thead><tr>{['Client', 'Status', 'Last request', 'Sends to', 'Settings', ''].map((h, n) => <th key={n} scope="col" className="text-left text-gray-500 font-normal pr-3 py-1 whitespace-nowrap">{h || <span className="sr-only">Actions</span>}</th>)}</tr></thead>
              <tbody>{rows.map((r) => {
                const e = (effective || []).find((x) => x.id === r.id) || {}
                const last = lastRequest(e)
                const sends = sendsTo(e.upstream && e.upstream !== '—' ? e.upstream : (r.profile && r.profile.upstream) || '', providers)
                return (
                <tr key={r.id} className="border-t border-white/5" data-testid={`clients-row-${r.id}`}>
                  <td className="pr-3 py-1 whitespace-nowrap">
                    <span className="font-mono" data-testid={`routing-client-${r.id}`}>{r.id}</span>
                    {profileLabel(cfg, r.id) ? <span className="ml-2 text-gray-400" data-testid={`clients-label-${r.id}`}>{profileLabel(cfg, r.id)}</span> : null}
                  </td>
                  <td className="pr-3 py-1 whitespace-nowrap">
                    {e.status ? <span className="inline-flex items-center gap-1 text-gray-400" data-testid={`clients-status-${r.id}`}>
                      <span aria-hidden="true" className={`inline-block w-2 h-2 rounded-full ${DOT[e.status] || 'bg-amber-400'}`} />{e.status}</span> : '—'}
                  </td>
                  <td className="pr-3 py-1 whitespace-nowrap" title={last.title || undefined}>{last.text}</td>
                  <td className="pr-3 py-1" title={sends.title || undefined} data-testid={`clients-sends-${r.id}`}>
                    <SendsTo v={sends} />
                  </td>
                  <td className="pr-3 py-1" data-testid={`clients-prot-${r.id}`}>{settingsSummary(r.profile, e.level)}</td>
                  <td className="pr-3 py-1 text-right">
                    <button type="button" className={BTN} disabled={saving || !!editing || !!writeBlock} title={writeBlock || undefined}
                      onClick={() => { setNotice(''); setEditing({ id: r.id, isNew: false, form: formFromProfile(r.profile) }) }}>Edit</button>
                  </td>
                </tr>)})}
              </tbody>
            </table>
            </div>
            <p className="text-xs text-gray-500" data-testid="clients-file">{fileLine(cfg)}</p>
          </>
        ) : null}
        {notice ? <p className="text-xs text-gray-200" role="status" data-testid="clients-notice">{notice}</p> : null}
      </section>

      {editing ? (
        <section className="rounded border border-white/10 px-3 py-2 space-y-3" aria-labelledby="clients-form-h" data-testid="clients-form">
          <h3 id="clients-form-h" className="text-sm text-gray-200">{editing.isNew ? 'Add client' : <>Edit client <span className="font-mono">{editing.id}</span></>}</h3>
          {provider ? (
            <div className="space-y-2" data-testid="clients-provider-flow">
              <p className="text-xs text-gray-400">Changing a provider for client {editing.id || '(new)'}. Your client changes are kept; Save or Cancel here to go back to them. {PROVIDER_RESTART}</p>
              {upCfg ? <ProviderForm key={`${provider.id}:${provider.isNew}`} cfg={upCfg} start={providerStart} canConfig={canConfig} frozen={!!initial}
                initialValidation={initial ? initial.providerValidation || null : null}
                onSaved={providerSaved} onClose={() => setProvider(null)} />
                : <p className="text-xs text-gray-400">Loading the saved providers…</p>}
            </div>
          ) : (
          <>
          {providerNote ? <p className="text-xs text-gray-300" role="status" data-testid="clients-provider-note">{providerNote}</p> : null}
          <fieldset disabled={saving} className="space-y-3">
            {editing.isNew ? (
              <div className="space-y-0.5" data-testid="clients-field-id">
                <label htmlFor="cl-f-id" className="block text-xs text-gray-300">Client id</label>
                <input id="cl-f-id" className={INPUT} value={editing.id} aria-invalid={idErr ? 'true' : undefined} aria-describedby={idErr ? 'cl-f-id-err' : undefined}
                  onChange={(e) => setEditing((x) => ({ ...x, id: e.target.value.trim() }))} />
                {idErr ? <p id="cl-f-id-err" className="text-xs text-amber-300" data-testid="clients-id-error">{idErr}.</p> : null}
              </div>) : null}
            <Group title="Basics" testid="clients-group-basics">
              {groupFields('basics').map((f) => <Field key={f.key} f={f} form={editing.form} set={set} isDefault={editing.id === 'default'} cfg={cfg} selfId={editing.id}
                after={f.key === 'upstream' ? <>{upstreamLinks}{(() => { const v = sendsTo(editing.form.upstream, providers)
                  return <p className="text-xs" title={v.title || undefined} data-testid="clients-provider-summary"><SendsTo v={v} /></p> })()}</> : null} />)}
            </Group>
            <Group title="Privacy" testid="clients-group-privacy">
              {groupFields('privacy').map((f) => <Field key={f.key} f={f} form={editing.form} set={set} isDefault={editing.id === 'default'} cfg={cfg} selfId={editing.id} />)}
              <ProtectionFields id={editing.id} form={editing.form} set={set} view={protView} options={options} />
            </Group>
            <Collapsible title="Advanced" defaultOpen={false} testid="clients-group-advanced"
              summary={nonDefault ? `${nonDefault} non-default setting${nonDefault === 1 ? '' : 's'}` : 'all default'}>
              <div className="grid gap-3 md:grid-cols-2">
                {groupFields('advanced').map((f) => <Field key={f.key} f={f} form={editing.form} set={set} isDefault={editing.id === 'default'} cfg={cfg} selfId={editing.id} />)}
              </div>
            </Collapsible>
          </fieldset>
          <div id="clients-validation" role="status" aria-live="polite" className="text-xs" data-testid="clients-validation">
            {!validation ? <span className="text-gray-400">Checking with the validator…</span>
              : validation.ok ? <span className="text-gray-200">Valid: the validator accepts this table.</span>
                : <ul className="text-amber-300 space-y-0.5">{(validation.issues || []).map((i, n) => <li key={n}>{`Not valid: ${issueSentence(i)}`}</li>)}</ul>}
          </div>
          <div className="grid gap-2 md:grid-cols-2" data-testid="clients-diff">
            <div><p className="text-xs text-gray-400">Before</p><pre className="text-xs font-mono text-gray-300 whitespace-pre-wrap">{diff.old}</pre></div>
            <div><p className="text-xs text-gray-400">After</p><pre className="text-xs font-mono text-gray-200 whitespace-pre-wrap">{diff.new}</pre></div>
          </div>
          {impact ? <p className="text-xs text-amber-300" data-testid="clients-impact">Note: {impact}</p> : null}
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className={BTN} disabled={!!block} aria-describedby="clients-save-why" onClick={save} data-testid="clients-save">{saving ? 'Saving…' : 'Save'}</button>
            <button type="button" className={BTN} onClick={discard} disabled={saving} data-testid="clients-cancel">Cancel</button>
            {current && current.canReset ? <button type="button" className={BTN} disabled={saving || dirty || !!writeBlock} title={dirty ? 'Save or cancel your changes first' : writeBlock || undefined}
              data-testid="clients-reset"
              onClick={() => setConfirm({ title: `Reset ${current.id} to built-in?`, body: `The file's changes to ${current.id} are removed; the built-in values apply again. The previous file is kept as a backup. ${impactNote(content, withoutProfile(content, current.id), current.id)}`, label: 'Reset', run: () => put(withoutProfile(content, current.id)) })}>Reset to built-in</button> : null}
            {current && current.canDelete ? <button type="button" className={BTN} disabled={saving || dirty || !!writeBlock} title={dirty ? 'Save or cancel your changes first' : writeBlock || undefined}
              data-testid="clients-delete"
              onClick={() => setConfirm({ title: `Delete client ${current.id}?`, body: `Requests that matched ${current.id} then get another client's settings or the default. The previous file is kept as a backup.`, label: 'Delete', danger: true, run: () => put(withoutProfile(content, current.id)) })}>Delete</button> : null}
            <span id="clients-save-why" className="text-xs text-gray-400">{block ? `Save is off: ${block}.` : 'Ready to save.'}</span>
          </div>
          {current && (current.canReset || current.canDelete) ? <p className="text-xs text-gray-500">{DELETE_NOTE}</p> : null}
          </>
          )}
        </section>
      ) : null}

      {confirm ? (
        <ConfirmDialog title={confirm.title} body={confirm.body} confirmLabel={confirm.label} danger={!!confirm.danger}
          onConfirm={confirm.run} onClose={() => setConfirm(null)} />
      ) : null}
    </div>
  )
}
