import React, { useEffect, useMemo, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import PageFrame from '../../components/ds/PageFrame'
import { Pill, Section, DisabledAction, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import { SettingsTabs } from './SettingsPages'
import * as m from '../../ds/telemetryRulesView'

const SELECT = 'bg-transparent border border-white/15 rounded px-2 py-1 text-xs font-mono text-gray-200'
const INPUT = 'bg-transparent border border-white/15 rounded px-2 py-1 text-xs font-mono text-gray-200'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50'
const OPT = 'bg-[#10151D]'

async function readJson(path, init) {
  const r = await apiFetch(path, init)
  const j = await r.json().catch(() => ({}))
  return { ok: r.ok, status: r.status, body: j }
}

async function loadAll() {
  const [schema, options, otel, audit] = await Promise.all([
    readJson('/api/telemetry/schema'), readJson('/api/telemetry/schema/options'),
    readJson('/api/config/otel').catch(() => null), readJson('/api/audit?limit=500').catch(() => null),
  ])
  if (schema.status === 403 || options.status === 403) throw new Error('Needs the config privilege (admin role)')
  if (!schema.ok || !options.ok) throw new Error(schema.body.error || options.body.error || `HTTP ${schema.status}`)
  return { schema: schema.body, options: options.body, otel: otel && otel.ok ? otel.body : null, audit: audit && audit.ok ? audit.body : null }
}

function Select({ label, value, options, onChange, disabled }) {
  return (
    <select aria-label={label} value={value ?? ''} disabled={disabled} onChange={e => onChange(e.target.value)} className={SELECT}>
      {value === '' || value == null ? <option value="" className={OPT}>Choose…</option> : null}
      {options.map(o => <option key={String(o.value)} value={o.value} className={OPT}>{o.label}</option>)}
    </select>
  )
}

function FieldErrors({ errors }) {
  return errors && errors.length ? <div role="alert" className="cc-text-meta text-red-300">{errors.map((e, i) => <div key={i}>{e.text}</div>)}</div> : null
}

/** One field row: the switch, the action dropdown (Rust-allowed only) and the parameter selects. */
function FieldRow({ row, disabled, onInclude, onAction, onParam, onClear, errors }) {
  return (
    <tr className="border-t border-white/5 align-top" data-testid={`field-${row.key}`}>
      <td className="py-1.5 pr-3 text-xs font-mono text-gray-200">{row.name}<div className="cc-text-label text-gray-500">{row.kind}, from {row.level}</div></td>
      <td className="py-1.5 pr-3">
        <label className="inline-flex items-center gap-1.5 text-xs text-gray-300">
          <input type="checkbox" role="switch" checked={row.include} disabled={disabled || !row.canInclude} onChange={e => onInclude(e.target.checked)} aria-label={`Send ${row.name}`} />
          {row.include ? 'Sent' : 'Left out'}
        </label>
        {!row.canInclude ? <div className="cc-text-label text-gray-500" data-testid="forbidden-reason">{row.reason}</div> : null}
      </td>
      <td className="py-1.5 pr-3">
        <Select label={`Action for ${row.name}`} value={row.action} options={row.actions} disabled={disabled || !row.canInclude} onChange={onAction} />
        <FieldErrors errors={errors} />
      </td>
      <td className="py-1.5 pr-3">
        <div className="flex gap-2 flex-wrap">
          {row.shape.map(s => (
            <label key={s.name} className="cc-text-label text-gray-400 flex items-center gap-1">{s.label}
              <Select label={`${s.label} for ${row.name}`} value={s.value} options={s.options} disabled={disabled} onChange={v => onParam(s.name, v)} />
            </label>))}
          {onClear ? <button type="button" className="cc-text-label text-gray-400 underline" onClick={onClear}>Remove override</button> : null}
        </div>
      </td>
    </tr>
  )
}

const HEAD = <thead><tr className="cc-text-label text-gray-500 text-left"><th className="font-normal pr-3">Field</th><th className="font-normal pr-3">Send it</th><th className="font-normal pr-3">How</th><th className="font-normal pr-3">Settings</th></tr></thead>

function FieldTable({ options, draft, setDraft, disabled, errors, openSet, toggle }) {
  const groups = useMemo(() => m.groupFields(options), [options])
  return (
    <div className="space-y-3">
      {groups.map(s => (
        <details key={s.signal} open={openSet.has(s.signal)} onToggle={e => toggle(s.signal, e.currentTarget.open)} className="rounded border border-white/10 p-2">
          <summary className="cursor-pointer text-xs font-bold text-gray-200">{s.label}</summary>
          {s.classes.map(c => (
            <div key={c.cls} className="mt-2">
              <div className="cc-text-meta text-gray-400 font-mono">{c.label}</div>
              <table className="w-full">{HEAD}<tbody>
                {c.fields.map(f => {
                  const row = m.fieldRow(options, draft, f.key)
                  return <FieldRow key={f.key} row={row} disabled={disabled} errors={errors[f.key]}
                    onInclude={on => setDraft(m.setInclude(draft, f.key, on, options))}
                    onAction={a => setDraft(m.setAction(draft, f.key, a, options))}
                    onParam={(n, v) => setDraft(m.setParam(draft, f.key, n, v, options))} />
                })}
              </tbody></table>
            </div>))}
        </details>))}
    </div>
  )
}

/** Override rows of one client or one user: add a field, set its (stricter) action. */
function Overrides({ options, draft, setDraft, scope, disabled, errors }) {
  const rows = m.overrideRows(options, draft, scope)
  const choices = m.overrideChoices(options, draft, scope)
  const [pick, setPick] = useState('')
  return (
    <div className="space-y-2">
      {rows.length ? <table className="w-full">{HEAD}<tbody>
        {rows.map(row => <FieldRow key={row.key} row={row} disabled={disabled} errors={errors[row.key]}
          onInclude={on => setDraft(m.setInclude(draft, row.key, on, options, scope))}
          onAction={a => setDraft(m.setAction(draft, row.key, a, options, scope))}
          onParam={(n, v) => setDraft(m.setParam(draft, row.key, n, v, options, scope))}
          onClear={() => setDraft(m.clearRule(draft, row.key, scope))} />)}
      </tbody></table> : <p className="cc-text-meta text-gray-500">No overrides here: the workspace rules apply.</p>}
      <div className="flex gap-2 items-center flex-wrap">
        <Select label="Field to override" value={pick} options={choices} disabled={disabled} onChange={setPick} />
        <button type="button" className={BTN} disabled={disabled || !pick} onClick={() => { setDraft(m.addOverride(draft, pick, options, scope)); setPick('') }}>Add override</button>
      </div>
    </div>
  )
}

function OverridePanel({ options, draft, setDraft, disabled, errors }) {
  const tabs = m.clientTabs(options)
  const [client, setClient] = useState(tabs[0]?.value || '')
  const [user, setUser] = useState('')
  const [mode, setMode] = useState('client')
  const users = m.userNames(draft)
  return (
    <div className="space-y-3">
      <div role="tablist" aria-label="Override scope" className="flex gap-1 flex-wrap">
        {[{ id: 'client', label: 'Per client' }, { id: 'user', label: 'Per person' }].map(t => (
          <button key={t.id} type="button" role="tab" aria-selected={mode === t.id} onClick={() => setMode(t.id)}
            className={`px-3 py-1 text-xs font-mono rounded ${mode === t.id ? 'bg-cyan-500/10 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{t.label}</button>))}
      </div>
      {mode === 'client' ? (
        <>
          <div role="tablist" aria-label="Client" className="flex gap-1 flex-wrap">
            {tabs.map(t => (
              <button key={t.value} type="button" role="tab" aria-selected={client === t.value} onClick={() => setClient(t.value)}
                className={`px-2.5 py-1 text-xs font-mono rounded border ${client === t.value ? 'border-cyan-400 text-cyan-200' : 'border-white/10 text-gray-400'}`}>{t.label}</button>))}
          </div>
          <p className="cc-text-meta text-gray-500">A client rule may be stricter than the workspace rule. It can also turn on a field the workspace left silent, within that field's class.</p>
          {client ? <Overrides options={options} draft={draft} setDraft={setDraft} scope={{ client }} disabled={disabled} errors={errors} /> : null}
        </>
      ) : (
        <>
          <p className="cc-text-meta text-gray-500">A person's rule can only be stricter than the workspace rule. A person's own choice is not a legal basis for sending more.</p>
          <label className="cc-text-meta text-gray-400 flex items-center gap-2 flex-wrap">Person id
            <input className={INPUT} aria-label="Person id" value={user} onChange={e => setUser(e.target.value)} maxLength={128} placeholder="the id the export sees" />
            {users.length ? <Select label="People with overrides" value="" options={users.map(u => ({ value: u, label: u }))} onChange={setUser} /> : null}
          </label>
          {user.trim() ? <Overrides options={options} draft={draft} setDraft={setDraft} scope={{ user: user.trim() }} disabled={disabled} errors={errors} /> : <p className="cc-text-meta text-gray-500">Enter a person id to edit their rules.</p>}
        </>
      )}
    </div>
  )
}

function ExtraAttributes({ options, draft, setDraft, disabled, errors }) {
  const [k, setK] = useState(''); const [val, setVal] = useState('')
  const problem = k || val ? m.extraProblem(k, val, draft, options) : null
  const list = m.extraList(draft)
  const max = options.max_extra_attributes ?? 16
  return (
    <div className="space-y-2">
      <p className="cc-text-meta text-gray-500">{m.EXTRA_NOTE} At most {max}.</p>
      <ul className="space-y-1">
        {list.map(e => (
          <li key={e.key} className="flex gap-2 items-center text-xs font-mono text-gray-200">{e.key} = {e.value}
            <button type="button" className="cc-text-label text-gray-400 underline" disabled={disabled} onClick={() => setDraft(m.removeExtra(draft, e.key))}>Remove {e.key}</button>
            <FieldErrors errors={errors[e.key]} /></li>))}
      </ul>
      <div className="flex gap-2 items-center flex-wrap">
        <input className={INPUT} aria-label="Attribute name" value={k} maxLength={64} onChange={e => setK(e.target.value)} placeholder="name, for example team" disabled={disabled} />
        <input className={INPUT} aria-label="Attribute value" value={val} maxLength={64} onChange={e => setVal(e.target.value)} placeholder="value, for example platform" disabled={disabled} />
        <button type="button" className={BTN} disabled={disabled || !k || !val || !!problem} onClick={() => { setDraft(m.addExtra(draft, k, val, options)); setK(''); setVal('') }}>Add attribute</button>
      </div>
      {problem ? <p role="status" className="cc-text-meta text-yellow-300">{problem}</p> : null}
    </div>
  )
}

function Recipients({ draft, setDraft, disabled, errors }) {
  const [id, setId] = useState(''); const [key, setKey] = useState('')
  const problem = id || key ? m.recipientProblem(id, key, draft) : null
  return (
    <div className="space-y-2">
      <p className="cc-text-meta text-yellow-200" data-testid="public-key-note">{m.KEY_NOTE}</p>
      <ul className="space-y-1">
        {(draft.recipients || []).map(r => (
          <li key={r.key_id} className="flex gap-2 items-center text-xs font-mono text-gray-200">{r.key_id}: {r.public_key.slice(0, 8)}…
            <button type="button" className="cc-text-label text-gray-400 underline" disabled={disabled} onClick={() => setDraft(m.removeRecipient(draft, r.key_id))}>Remove {r.key_id}</button>
            <FieldErrors errors={errors[r.key_id]} /></li>))}
      </ul>
      <div className="flex gap-2 items-center flex-wrap">
        <input className={INPUT} aria-label="Recipient key name" value={id} maxLength={64} onChange={e => setId(e.target.value)} placeholder="key name, for example works-council" disabled={disabled} />
        <input className={INPUT} aria-label="Recipient PUBLIC key" value={key} maxLength={43} onChange={e => setKey(e.target.value)} placeholder="public key, 43 characters" disabled={disabled} autoComplete="off" spellCheck={false} />
        <button type="button" className={BTN} disabled={disabled || !id || !key || !!problem} onClick={() => { setDraft(m.addRecipient(draft, id, key)); setId(''); setKey('') }}>Add recipient</button>
      </div>
      {problem ? <p role="status" className="cc-text-meta text-yellow-300">{problem}</p> : null}
    </div>
  )
}

function Preview({ options, draft }) {
  const signals = m.previewSignals(options)
  const clients = m.clientTabs(options)
  const [signal, setSignal] = useState('span'); const [client, setClient] = useState(''); const [user, setUser] = useState('')
  const [answer, setAnswer] = useState(null); const [failed, setFailed] = useState('')
  const body = JSON.stringify(m.previewBody(draft, options, { signal, client, user: user.trim() }))
  useEffect(() => {
    let live = true
    const t = setTimeout(async () => {
      try {
        const r = await readJson('/api/telemetry/schema/preview', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body })
        if (!live) return
        if (r.ok) { setAnswer(m.previewRows(r.body)); setFailed('') } else { setAnswer(null); setFailed(r.body.error || `HTTP ${r.status}`) }
      } catch { if (live) { setAnswer(null); setFailed('Could not reach the server.') } }
    }, 400)
    return () => { live = false; clearTimeout(t) }
  }, [body])
  const errs = answer ? m.errorsByField(answer.errors) : {}
  return (
    <div className="space-y-2" data-testid="telemetry-preview">
      <p className="cc-text-meta text-gray-500">{m.SYNTHETIC_NOTE}</p>
      <div className="flex gap-2 items-center flex-wrap">
        <Select label="Preview signal" value={signal} options={signals} onChange={setSignal} />
        <Select label="Preview as client" value={client} options={[{ value: '', label: 'Any client' }, ...clients]} onChange={setClient} />
        <input className={INPUT} aria-label="Preview as person" value={user} onChange={e => setUser(e.target.value)} placeholder="person id (optional)" maxLength={128} />
      </div>
      {failed ? <p role="status" className="cc-text-meta text-yellow-300">Preview unavailable: {failed}</p> : null}
      {answer && answer.errors.length ? <div role="alert" className="cc-text-meta text-red-300">The draft is not valid yet: {Object.entries(errs).map(([f, es]) => `${f || 'profile'}: ${es.map(e => e.text).join(' ')}`).join(' | ')}</div> : null}
      {answer && !answer.errors.length ? (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
          <div><div className="text-xs font-bold text-gray-200">What would leave</div>
            {answer.exported.length ? <ul className="cc-text-meta font-mono text-gray-300">{answer.exported.map(e => <li key={e.name}>{e.name} = {e.value}</li>)}</ul> : <p className="cc-text-meta text-gray-500">Nothing.</p>}</div>
          <div><div className="text-xs font-bold text-gray-200">What was left out</div>
            {answer.dropped.length ? <ul className="cc-text-meta font-mono text-gray-300">{answer.dropped.map((d, i) => <li key={i}>{d.field}: {d.reason}</li>)}</ul> : <p className="cc-text-meta text-gray-500">Nothing.</p>}</div>
        </div>) : null}
    </div>
  )
}

/** Mode, minimum group size, storage epoch and retention. Every fixed-set field is a dropdown fed by the Rust options. */
function PrivacyControls({ options, saved, draft, setDraft, disabled, errors }) {
  const mode = draft.mode || 'standard'
  const banner = m.modeChangeBanner(saved, draft)
  const notice = m.aggregateNotice(draft, options)
  const nothing = m.recordNothingNote(draft)
  const [days, setDays] = useState(String(draft.retention_days ?? ''))
  useEffect(() => { setDays(String(draft.retention_days ?? '')) }, [draft.retention_days])
  const dayProblem = m.retentionProblem(days, options)
  const weak = m.groupSizeWarning(draft.min_group_size)
  const lim = options.retention_days || {}
  const fieldErr = (k) => <FieldErrors errors={errors[k]} />
  return (
    <div className="space-y-3" data-testid="privacy-controls">
      <div className="flex gap-3 items-start flex-wrap">
        <label className="cc-text-label text-gray-400 flex flex-col gap-1">Mode
          <Select label="Mode" value={m.modeSelectValue(mode)} options={m.modeOptions(options)} disabled={disabled} onChange={v => setDraft(m.setMode(draft, v))} />
          {fieldErr('mode')}
        </label>
        <label className="cc-text-label text-gray-400 flex flex-col gap-1">Minimum group size
          <Select label="Minimum group size" value={draft.min_group_size} options={m.groupSizeOptions(options, draft.min_group_size)} disabled={disabled} onChange={v => setDraft(m.setMinGroupSize(draft, v))} />
          {fieldErr('min_group_size')}
        </label>
        <label className="cc-text-label text-gray-400 flex flex-col gap-1">Storage epoch (pseudonyms change)
          <Select label="Storage epoch" value={draft.storage_epoch} options={m.storageEpochOptions(options)} disabled={disabled} onChange={v => setDraft(m.setStorageEpoch(draft, v))} />
          {fieldErr('storage_epoch')}
        </label>
        <label className="cc-text-label text-gray-400 flex flex-col gap-1">Retention (days, {lim.min ?? 7} to {lim.max ?? 3650})
          <input type="number" className={INPUT} aria-label="Retention days" value={days} min={lim.min} max={lim.max} step={1} disabled={disabled}
            onChange={e => { setDays(e.target.value); if (!m.retentionProblem(e.target.value, options)) setDraft(m.setRetentionDays(draft, e.target.value)) }} />
          {fieldErr('retention_days')}
        </label>
      </div>
      {dayProblem ? <p role="status" className="cc-text-meta text-yellow-300">{dayProblem}</p> : null}
      {weak ? <p role="status" className="cc-text-meta text-yellow-300" data-testid="weak-group">{weak}</p> : null}
      {nothing ? <p className="cc-text-meta text-gray-400" data-testid="record-nothing-note">{nothing}</p> : null}
      {banner ? <p role="status" className="rounded border border-yellow-400/40 p-2 cc-text-meta text-yellow-100" data-testid="mode-change-banner">{banner}</p> : null}
      {notice ? (
        <div className="rounded border border-white/15 p-2 cc-text-meta text-gray-300" data-testid="aggregate-notice">
          <p>{notice.text}</p>
          <ul className="list-disc pl-5 mt-1">{notice.pages.map(p => <li key={p}>{p}</li>)}</ul>
        </div>) : null}
    </div>
  )
}

function Editor({ data, reload }) {
  const { schema, options, otel, audit } = data
  const isAdmin = useIsAdmin()
  const [saved, setSaved] = useState(() => m.draftFrom(schema.profile, options))
  const [draft, setDraftRaw] = useState(saved)
  const [errList, setErrList] = useState([])
  const [bodyErr, setBodyErr] = useState('')
  const [failed, setFailed] = useState(false)
  const [openSet, setOpenSet] = useState(() => new Set(['resource', 'span']))
  const toggle = (sig, open) => setOpenSet(s => { if (s.has(sig) === open) return s; const n = new Set(s); if (open) n.add(sig); else n.delete(sig); return n })
  const [msg, setMsg] = useState(null)
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)
  // Editing a field clears the server errors of that field (and of its override rows).
  const setDraft = (next) => {
    const keys = m.changedKeys(draft, next)
    if (keys.size) { const left = m.dropErrors(errList, keys); setErrList(left); if (!left.length) setBodyErr('') }
    setDraftRaw(next)
  }
  const errors = m.errorsByField(errList)
  const summary = m.errorSummary(errList, draft, bodyErr)
  const diff = useMemo(() => m.diffProfiles(saved, draft), [saved, draft])
  const warn = m.pseudonymsChangeHint(saved, draft)
  const status = m.loadStatus(otel, schema.workspace)
  const audits = m.auditRows(audit)
  const disabled = !isAdmin || busy

  async function loadPreset(name) {
    if (!name) return
    const r = await readJson(`/api/telemetry/schema/preset/${encodeURIComponent(name)}`)
    if (r.ok) { setDraft(m.applyPreset(draft, r.body)); setOpenSet(new Set(['resource', 'span'])); setMsg({ ok: true, text: `Loaded the ${name} preset into the draft. Nothing is saved yet.` }) }
    else setMsg({ ok: false, text: 'Could not load the preset.' })
  }
  async function save() {
    setBusy(true); setMsg(null)
    try {
      const r = await readJson('/api/telemetry/schema', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(draft) })
      if (r.ok) {
        setSaved(draft); setErrList([]); setBodyErr(''); setFailed(false); setOpenSet(new Set(['resource', 'span'])); setConfirm(false)
        setMsg({ ok: true, text: r.body.pseudonyms_change ? m.PSEUDONYMS_CHANGED : 'Saved. The proxy picks it up within a minute, no restart.' })
      } else {
        const list = Array.isArray(r.body.errors) ? r.body.errors : []
        setErrList(list); setFailed(true); setOpenSet(s => m.latchOpen(s, m.signalsWithErrors(list))); setBodyErr(r.body.error || r.body.detail || `The server refused the save (HTTP ${r.status}) and gave no reason.`)
        setMsg({ ok: false, text: '' })
      }
    } catch { setMsg({ ok: false, text: 'Could not reach the server.' }) } finally { setBusy(false) }
  }
  return (
    <div className="space-y-4" data-testid="telemetry-schema">
      <div role={status.locked ? 'alert' : 'status'} data-testid="load-status"
        className={`rounded-lg border p-3 text-xs ${status.locked ? 'border-red-400/60 bg-red-500/10 text-red-200 font-bold' : 'border-white/10 text-gray-400'}`}>
        {status.locked ? 'Locked to Strict. ' : ''}{status.text}
      </div>
      <p className="rounded-lg border border-yellow-400/30 p-3 text-xs text-yellow-100" data-testid="gdpr-note">{m.GDPR_NOTE}</p>

      <Section title="Start from a preset" hint="Loads the preset into the draft. Your extra attributes and recipient keys stay." testid="schema-preset">
        <div className="flex gap-2 items-center flex-wrap">
          <Select label="Preset" value="" options={m.presetOptions(options)} disabled={disabled} onChange={loadPreset} />
          {draft.preset ? <Pill tone="info">From {draft.preset}</Pill> : null}
        </div>
      </Section>

      <Section title="Privacy mode" hint="What is stored and who may look at it. Pseudonymised data is still personal data." testid="schema-mode">
        <PrivacyControls options={options} saved={saved} draft={draft} setDraft={setDraft} disabled={disabled} errors={errors} />
      </Section>

      <Section title="What leaves, field by field" hint="Switch a field off to leave it out. The choices offered are the ones the export rules allow for that field." testid="schema-fields">
        <FieldTable options={options} draft={draft} setDraft={setDraft} disabled={disabled} errors={errors} openSet={openSet} toggle={toggle} />
      </Section>

      <Section title="Overrides" hint="A client or a person may be stricter than the workspace." testid="schema-overrides">
        <OverridePanel options={options} draft={draft} setDraft={setDraft} disabled={disabled} errors={errors} />
      </Section>

      <Section title="Extra attributes" testid="schema-extra">
        <ExtraAttributes options={options} draft={draft} setDraft={setDraft} disabled={disabled} errors={errors} />
      </Section>

      <Section title="Encryption recipients" hint="Used by the Encrypt action." testid="schema-recipients">
        <Recipients draft={draft} setDraft={setDraft} disabled={disabled} errors={errors} />
      </Section>

      <Section title="Preview" hint="What a made-up record becomes under the draft." testid="schema-preview">
        <Preview options={options} draft={draft} />
      </Section>

      <Section title={`Unsaved changes (${diff.length})`} testid="schema-diff">
        {diff.length ? <ul className="text-xs font-mono text-gray-300 space-y-0.5">{diff.map((d, i) => <li key={i}>{d.scope}: {d.key}, {d.from} to {d.to}</li>)}</ul> : <p className="cc-text-meta text-gray-500">No changes.</p>}
        {warn ? <label className="flex items-start gap-2 text-xs text-yellow-200" data-testid="pseudonyms-warning"><input type="checkbox" checked={confirm} onChange={e => setConfirm(e.target.checked)} disabled={disabled} />
          <span>{m.PSEUDONYMS_ONCE} Tick to confirm.</span></label> : null}
        <div className="flex gap-2 items-center flex-wrap">
          {isAdmin ? <button type="button" className={BTN} disabled={busy || !diff.length || (warn && !confirm)} onClick={save}>Save schema</button> : <DisabledAction label="Save schema" reason={MANAGE_REASON} />}
          <button type="button" className="px-2.5 py-1 rounded border border-white/15 text-xs text-gray-300 disabled:opacity-50" disabled={busy || !diff.length} onClick={() => { setDraft(saved); setErrList([]); setBodyErr(''); setFailed(false); setOpenSet(new Set(['resource', 'span'])); setConfirm(false) }}>Discard changes</button>
          {msg ? <span role="status" className={`cc-text-meta ${msg.ok ? 'text-green-300' : 'text-red-300'}`}>{msg.ok || msg.text ? msg.text : (m.failureLine(errList) || (bodyErr ? 'Not saved.' : ''))}</span> : null}
        </div>
        {summary.length ? (
          <div role="alert" className="rounded border border-red-400/50 p-2 cc-text-meta text-red-200 space-y-0.5" data-testid="save-errors">
            <div className="font-bold">The server refused this schema:</div>
            {summary.map((s, i) => <div key={i}><span className="font-mono">{s.field}</span>: {s.text}{s.whereText ? <span className="text-red-300/80"> ({s.whereText})</span> : null}</div>)}
          </div>) : null}
      </Section>

      <Section title="Change history" hint="Who saved a schema, and when. The digest identifies the saved profile." testid="schema-audit">
        {audit == null ? <p className="cc-text-meta text-gray-500">The audit log could not be read.</p>
          : audits.length ? <ul className="text-xs font-mono text-gray-300 space-y-0.5">{audits.map((a, i) => <li key={i}>{a.at} · {a.actor} · {a.digest}</li>)}</ul>
            : <p className="cc-text-meta text-gray-500">No schema change recorded yet.</p>}
      </Section>
    </div>
  )
}

export default function TelemetrySchemaPage() {
  const [{ data, loading, error }, reload] = useLoad(loadAll)
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Settings: telemetry schema</h1>} title="Settings: telemetry schema" about="Choose which fields leave this install and how each one is changed first. Pseudonymised data is still personal data." testid="settings-page">
      <SettingsTabs />
      {error ? <p className="text-xs text-gray-500 font-mono" role="status">Unavailable: {error}</p> : loading || !data ? <div className="skeleton h-20" /> : <Editor key={data.schema.digest} data={data} reload={reload} />}
      <InfoTip label="About the telemetry schema">Rules are checked by the server on every save. The proxy applies the saved schema without a restart. If the stored schema ever cannot be installed, the workspace is locked to the Strict preset until it is fixed.</InfoTip>
    </PageFrame>
  )
}
