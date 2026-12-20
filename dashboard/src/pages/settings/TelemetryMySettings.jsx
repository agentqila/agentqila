import React, { useMemo, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import PageFrame from '../../components/ds/PageFrame'
import { Pill, Section } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import { SettingsTabs } from './SettingsPages'
import * as m from '../../ds/telemetryRulesView'
import * as my from '../../ds/telemetryMyRulesView'

const SELECT = 'bg-transparent border border-white/15 rounded px-2 py-1 text-xs font-mono text-gray-200'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50'
const OPT = 'bg-[#10151D]'

async function readJson(path, init) {
  const r = await apiFetch(path, init)
  const j = await r.json().catch(() => ({}))
  return { ok: r.ok, status: r.status, body: j }
}

async function load() {
  const r = await readJson('/api/telemetry/schema/me')
  const st = my.meState(r)
  if (!st.blocked && !r.ok) throw new Error(r.body.reason || r.body.error || `HTTP ${r.status}`)
  return st
}

function Select({ label, value, options, onChange, disabled }) {
  return (
    <select aria-label={label} value={value ?? ''} disabled={disabled} onChange={e => onChange(e.target.value)} className={SELECT}>
      {options.map(o => <option key={String(o.value)} value={o.value} className={OPT}>{o.label}</option>)}
    </select>
  )
}

function Row({ row, disabled, errors, onInclude, onAction, onParam, onClear }) {
  return (
    <tr className="border-t border-white/5 align-top" data-testid={`my-field-${row.key}`}>
      <td className="py-1.5 pr-3 text-xs font-mono text-gray-200">{row.name}<div className="cc-text-label text-gray-500">{row.kind}</div></td>
      <td className="py-1.5 pr-3 text-xs text-gray-300">{row.workspace}<div className="cc-text-label text-gray-500">{row.workspaceSource === 'workspace' ? 'set by your workspace' : 'the standard rule'}</div></td>
      <td className="py-1.5 pr-3">
        <label className="inline-flex items-center gap-1.5 text-xs text-gray-300">
          <input type="checkbox" role="switch" checked={row.include} disabled={disabled || !row.canSwitch} onChange={e => onInclude(e.target.checked)} aria-label={`Send my ${row.name}`} />
          {row.include ? 'Sent' : 'Left out'}
        </label>
        {row.locked ? <div className="cc-text-label text-gray-500" data-testid="my-locked-reason">{row.locked}</div> : null}
      </td>
      <td className="py-1.5 pr-3">
        {row.canSwitch ? <Select label={`My action for ${row.name}`} value={row.action} options={row.actions} disabled={disabled} onChange={onAction} /> : null}
        {errors && errors.length ? <div role="alert" className="cc-text-meta text-red-300">{errors.map((e, i) => <div key={i}>{e.text}</div>)}</div> : null}
      </td>
      <td className="py-1.5 pr-3">
        <div className="flex gap-2 flex-wrap">
          {row.canSwitch ? row.shape.map(s => (
            <label key={s.name} className="cc-text-label text-gray-400 flex items-center gap-1">{s.label}
              <Select label={`${s.label} for ${row.name}`} value={s.value} options={s.options} disabled={disabled} onChange={v => onParam(s.name, v)} />
            </label>)) : null}
          {row.own ? <button type="button" className="cc-text-label text-gray-400 underline" onClick={onClear}>Back to the workspace rule</button> : null}
        </div>
      </td>
    </tr>
  )
}

function Editor({ me, blocked, reason }) {
  const [saved, setSaved] = useState(me)
  const [draft, setDraftRaw] = useState(() => my.myDraft(me))
  const [errList, setErrList] = useState([])
  const [bodyErr, setBodyErr] = useState('')
  const [openSet, setOpenSet] = useState(() => new Set(['span']))
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  const setDraft = (next) => {
    const keys = m.changedKeys(draft, next)
    if (keys.size) { const left = m.dropErrors(errList, keys); setErrList(left); if (!left.length) setBodyErr('') }
    setDraftRaw(next)
  }
  const errors = m.errorsByField(errList)
  const summary = m.errorSummary(errList, draft, bodyErr)
  const groups = useMemo(() => my.myRows(saved, draft), [saved, draft])
  const diff = useMemo(() => my.myDiff(saved, draft), [saved, draft])
  const toggle = (sig, open) => setOpenSet(s => { if (s.has(sig) === open) return s; const n = new Set(s); if (open) n.add(sig); else n.delete(sig); return n })

  async function save() {
    setBusy(true); setMsg(null)
    try {
      const body = my.rulesBody(draft, saved)
      const r = await readJson('/api/telemetry/schema/me', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      if (r.ok) {
        setSaved({ ...saved, overrides: body.rules }); setErrList([]); setBodyErr('')
        setMsg({ ok: true, text: my.SAVED_NOTE })
      } else {
        const list = Array.isArray(r.body.errors) ? r.body.errors : []
        setErrList(list); setOpenSet(s => m.latchOpen(s, m.signalsWithErrors(list)))
        setBodyErr(r.body.error || `The server refused the save (HTTP ${r.status}) and gave no reason.`)
        setMsg({ ok: false, text: '' })
      }
    } catch { setMsg({ ok: false, text: 'Could not reach the server.' }) } finally { setBusy(false) }
  }

  const exported = Object.entries(saved.preview?.span?.exported || {})
  return (
    <div className="space-y-4" data-testid="telemetry-my-settings">
      <div className="rounded-lg border border-white/10 p-3 text-xs text-gray-300 space-y-1" data-testid="my-notes">
        <p>{my.MY_NOTE}</p>
        <p>{my.BASIS_NOTE}</p>
        <p className="text-yellow-100">{my.PSEUDONYM_NOTE}</p>
      </div>
      {blocked ? <p role="status" className="rounded-lg border border-white/10 p-3 text-xs text-gray-300" data-testid="my-not-attributable">{reason}</p>
        : <p className="cc-text-meta text-gray-400" data-testid="my-attribution">{my.attributionLine(saved)}</p>}
      {blocked ? null : <Section title="Your fields" hint={`Signed in as ${saved.principal}. Leave a field out, or change it more than your workspace does.`} testid="my-fields">
        <div className="space-y-3">
          {groups.map(s => (
            <details key={s.signal} open={openSet.has(s.signal)} onToggle={e => toggle(s.signal, e.currentTarget.open)} className="rounded border border-white/10 p-2">
              <summary className="cursor-pointer text-xs font-bold text-gray-200">{s.label}</summary>
              <table className="w-full"><thead><tr className="cc-text-label text-gray-500 text-left">
                <th className="font-normal pr-3">Field</th><th className="font-normal pr-3">Your workspace</th><th className="font-normal pr-3">Send mine</th><th className="font-normal pr-3">How</th><th className="font-normal pr-3">Settings</th></tr></thead>
              <tbody>
                {s.rows.map(r => <Row key={r.key} row={r} disabled={busy} errors={errors[r.key]}
                  onInclude={on => setDraft(my.setMyInclude(draft, r.key, on, saved))}
                  onAction={a => setDraft(my.setMyAction(draft, r.key, a, saved))}
                  onParam={(n, val) => setDraft(my.setMyParam(draft, r.key, n, val, saved))}
                  onClear={() => setDraft(my.clearMine(draft, r.key, saved))} />)}
              </tbody></table>
            </details>))}
        </div>
      </Section>}
      {blocked ? null : <Section title={`Unsaved changes (${diff.length})`} testid="my-diff">
        {diff.length ? <ul className="text-xs font-mono text-gray-300 space-y-0.5">{diff.map((d, i) => <li key={i}>{d.key}: {d.from} to {d.to}</li>)}</ul> : <p className="cc-text-meta text-gray-500">No changes.</p>}
        <div className="flex gap-2 items-center flex-wrap">
          <button type="button" className={BTN} disabled={busy || !diff.length} onClick={save}>Save my settings</button>
          <button type="button" className="px-2.5 py-1 rounded border border-white/15 text-xs text-gray-300 disabled:opacity-50" disabled={busy || !diff.length} onClick={() => { setDraftRaw(my.myDraft(saved)); setErrList([]); setBodyErr('') }}>Discard changes</button>
          {msg ? <span role="status" className={`cc-text-meta ${msg.ok ? 'text-green-300' : 'text-red-300'}`}>{msg.ok || msg.text ? msg.text : (m.failureLine(errList) || (bodyErr ? 'Not saved.' : ''))}</span> : null}
        </div>
        {summary.length ? (
          <div role="alert" className="rounded border border-red-400/50 p-2 cc-text-meta text-red-200 space-y-0.5" data-testid="my-save-errors">
            <div className="font-bold">The server refused your settings:</div>
            {summary.map((s, i) => <div key={i}><span className="font-mono">{s.field}</span>: {s.text}</div>)}
          </div>) : null}
      </Section>}
      {blocked ? null : <Section title="What would leave for you" hint="A made-up record, as of the last load. No real data is read." testid="my-preview">
        {exported.length ? <ul className="cc-text-meta font-mono text-gray-300 space-y-0.5">{exported.map(([k, val]) => <li key={k}>{k} = {String(val)}</li>)}</ul> : <p className="cc-text-meta text-gray-500">Nothing.</p>}
      </Section>}
      {blocked ? null : <Pill tone="info">Digest {String(saved.digest || '').slice(0, 12) || 'none stored yet'}</Pill>}
    </div>
  )
}

export default function TelemetryMySettingsPage() {
  const [{ data, loading, error }] = useLoad(load)
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Settings: my telemetry</h1>} title="Settings: my telemetry" about="Choose to send less of your own data than your workspace does. You can only make it stricter." testid="settings-page">
      <SettingsTabs />
      {error ? <p className="text-xs text-gray-500 font-mono" role="status">Unavailable: {error}</p> : loading || !data ? <div className="skeleton h-20" /> : <Editor key={data.me.digest || 'none'} me={data.me} blocked={data.blocked} reason={data.reason} />}
      <InfoTip label="About my telemetry settings">Your settings are checked by the server on every save, and they can never show more than your workspace allows.</InfoTip>
    </PageFrame>
  )
}
