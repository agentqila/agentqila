import React, { useCallback, useEffect, useRef, useState } from 'react'
import Alert from '../components/ds/Alert'
import { usePolling } from '../components/ds/usePolling'
import { apiFetch } from '../api'
import { fetchJson } from '../runsShared'
import { PageHeader } from './account/common'

// Admin console > Setup. One page for what `aq quickstart` decided: the deployment mode, a preset, and the adopters (one per
// framework or client). It calls the SAME registry the CLI does (/api/setup/*, which write through the instance-settings
// registry), so a change here and `aq` produce the same diff. Every fixed-set field is a select whose options come from the
// API (Rust owns them). A browser cannot write ~/.claude or a project's .env, so an adopter is shown with the exact `aq adopt`
// command, never applied from here. The parts are controlled (setupRender.test.js renders them); the wizard reuses them.

const SELECT = 'bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const BTN = 'px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-200 text-sm font-semibold hover:bg-cyan-500/25 disabled:opacity-50 disabled:cursor-not-allowed'
const BTN2 = 'px-3 py-1.5 rounded border border-white/10 text-gray-300 text-sm hover:bg-white/5 disabled:opacity-50 disabled:cursor-not-allowed'
const CARD = 'glass-card p-5 space-y-3'

const yn = v => (v === true ? 'yes' : v === false ? 'no' : 'not reported')

/** Deployment mode: a select over the Rust choices and Save. `view` = GET /api/setup/mode; `draft` the chosen value. */
export function ModePicker({ view, draft, onDraft, onSave, busy = false, error = '', saved = false, id = 'setup-mode' }) {
  if (!view) return null
  const value = draft || view.mode
  return (
    <section className={CARD} data-testid="setup-mode">
      <h2 className="text-base font-semibold text-white">Mode</h2>
      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor={id} className="text-sm text-gray-300">Deployment mode</label>
        <select id={id} className={SELECT} value={value} disabled={view.locked || busy} onChange={e => onDraft(e.target.value)} data-testid="setup-mode-select">
          {view.choices.map(c => <option key={c} value={c}>{c}</option>)}
        </select>
        <button type="button" className={BTN} disabled={view.locked || busy || value === view.mode} onClick={onSave} data-testid="setup-mode-save">Save</button>
      </div>
      <p className="cc-text-meta text-gray-400" data-testid="setup-mode-note">
        {`In force: ${view.mode} (${view.source}).`}
        {view.locked ? ' An environment variable sets it; change it there.' : ''}
        {view.pending_restart ? ' A restart applies the change.' : ''}
        {saved && !view.pending_restart ? ' Saved.' : ''}
      </p>
      {error ? <Alert tone="error" testid="setup-mode-error"><p>{error}</p></Alert> : null}
    </section>
  )
}

/** Preset: choose, show the registry diff, apply. `plan` = the last POST /api/setup/preset answer. */
export function PresetPanel({ view, draft, onDraft, plan, onPlan, onApply, busy = false, error = '' }) {
  if (!view) return null
  const value = draft || view.default
  const pending = plan && plan.changes.filter(c => c.changed)
  return (
    <section className={CARD} data-testid="setup-preset">
      <h2 className="text-base font-semibold text-white">Preset</h2>
      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor="setup-preset-select" className="text-sm text-gray-300">Preset</label>
        <select id="setup-preset-select" className={SELECT} value={value} disabled={busy} onChange={e => onDraft(e.target.value)} data-testid="setup-preset-select">
          {view.choices.map(c => <option key={c} value={c}>{c}</option>)}
        </select>
        <button type="button" className={BTN2} disabled={busy} onClick={() => onPlan(value)} data-testid="setup-preset-plan">Show changes</button>
        <button type="button" className={BTN} disabled={busy || !plan || !pending.length || plan.preset !== value || plan.applied} onClick={() => onApply(value)} data-testid="setup-preset-apply">Apply</button>
      </div>
      {plan ? (
        <div data-testid="setup-preset-diff" className="text-sm text-gray-300">
          {pending.length
            ? <ul className="list-disc pl-5">{pending.map(c => <li key={c.name}><code>{c.name}</code>: {c.from} to {c.to}</li>)}</ul>
            : <p>{plan.applied ? 'Applied.' : 'Nothing to change: this install already matches.'}</p>}
          {plan.info && Object.keys(plan.info).length
            ? <p className="cc-text-meta text-gray-400">{Object.entries(plan.info).map(([k, v]) => `${k}: ${String(v)}`).join(', ')}</p> : null}
        </div>
      ) : null}
      {error ? <Alert tone="error" testid="setup-preset-error"><p>{error}</p></Alert> : null}
    </section>
  )
}

/** Adopters: the Rust registry with detected / applied / verified and, per row, the command to run on the host. */
export function AdoptersTable({ data, mode, onMode, id = 'setup-adopter-mode' }) {
  if (!data) return null
  const notHere = data.host_state === 'not_reported'
  return (
    <section className={CARD} data-testid="setup-adopters">
      <h2 className="text-base font-semibold text-white">Adopters</h2>
      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor={id} className="text-sm text-gray-300">Wire for mode</label>
        <select id={id} className={SELECT} value={mode || ''} onChange={e => onMode(e.target.value)} data-testid="setup-adopter-mode">
          {data.modes.map(m => <option key={m} value={m}>{m}</option>)}
        </select>
      </div>
      <p className="cc-text-meta text-gray-400" data-testid="setup-adopters-note">
        {notHere ? 'This dashboard is not on your machine, so detection is not shown. Run each command where your agent runs.'
          : 'Files on your machine are changed only by the command, never from this page. Without --yes it shows the diff.'}
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-sm text-left" aria-label="Adopters">
          <thead className="text-gray-400">
            <tr><th scope="col" className="py-1 pr-3">Adopter</th><th scope="col" className="pr-3">Kind</th><th scope="col" className="pr-3">Found</th><th scope="col" className="pr-3">Applied</th><th scope="col" className="pr-3">Verified</th><th scope="col">Command</th></tr>
          </thead>
          <tbody>
            {data.adopters.map(a => (
              <tr key={a.id} className="border-t border-white/5 align-top" data-testid={`setup-adopter-${a.id}`}>
                <td className="py-1 pr-3 text-gray-100">{a.label}</td>
                <td className="pr-3 text-gray-400">{a.kind}</td>
                <td className="pr-3">{yn(a.installed)}</td>
                <td className="pr-3">{yn(a.applied)}</td>
                <td className="pr-3">{a.verified || 'not reported'}</td>
                <td>{a.command ? <code data-testid="setup-adopter-command">{a.command}</code> : <span className="text-gray-500">{a.status === 'queued' ? 'queued' : `not for ${mode}`}</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

/** The live panel: "governed: yes" once a request has been seen after the panel opened (GET /api/connect/last-seen). */
export function GovernedPanel({ answer, error = false }) {
  const seen = !!(answer && answer.seen)
  const f = answer && answer.first_after
  return (
    <section className={CARD} data-testid="setup-governed" aria-live="polite">
      <h2 className="text-base font-semibold text-white">Live check</h2>
      <p className={`text-sm font-mono ${seen ? 'text-emerald-300' : 'text-gray-300'}`} data-testid="setup-governed-line">{seen ? 'governed: yes' : 'governed: not yet'}</p>
      <p className="cc-text-meta text-gray-400" data-testid="setup-governed-note">
        {error ? 'The dashboard could not read the proxy just now; retrying.'
          : seen ? `A request went through${f && f.route ? ` (${f.route}${f.status ? `, ${f.status}` : ''})` : ''}.`
            : 'Send one request from your agent; this updates by itself.'}
      </p>
    </section>
  )
}

export function SetupExport({ text }) {
  if (!text) return null
  return (
    <section className={CARD} data-testid="setup-export">
      <h2 className="text-base font-semibold text-white">Settings export</h2>
      <p className="cc-text-meta text-gray-400">What the registry holds now, as lines for a file. The file is an export; this page and `aq` change the registry.</p>
      <pre className="text-xs text-gray-300 overflow-x-auto" tabIndex={0} aria-label="Settings export">{text}</pre>
    </section>
  )
}

async function send(path, method, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  const d = await r.json().catch(() => ({}))
  return { r, d }
}

/** The words for a refused change: the server's reason in one plain sentence, never the raw body. */
export function refusalWords(status, d, fallback = 'The change was not saved. Try again.') {
  if (status === 403) return 'Only an administrator can change this.'
  if (status === 409) return 'An environment variable sets this; change it there.'
  if (status === 422) return d && d.choices ? `Choose one of: ${d.choices.join(', ')}.` : 'That value is not one of the choices.'
  return fallback
}

/** Reads the three setup resources and holds their drafts; used by the page and by the first-run wizard. */
export function useSetup() {
  const [mode, setMode] = useState(null)
  const [preset, setPreset] = useState(null)
  const [adopters, setAdopters] = useState(null)
  const [exp, setExp] = useState('')
  const [forbidden, setForbidden] = useState(false)
  const [failed, setFailed] = useState(false)
  const [draftMode, setDraftMode] = useState('')
  const [adopterMode, setAdopterMode] = useState('')
  const [draftPreset, setDraftPreset] = useState('')
  const [plan, setPlan] = useState(null)
  const [busy, setBusy] = useState(false)
  const [modeError, setModeError] = useState('')
  const [presetError, setPresetError] = useState('')
  const [saved, setSaved] = useState(false)
  const gone = r => { if (r && r.status === 403) { setForbidden(true); return true } return false }

  const loadAdopters = useCallback(m => fetchJson(`/api/setup/adopters${m ? `?mode=${encodeURIComponent(m)}` : ''}`).then(setAdopters, e => { if (!gone(e)) setFailed(true) }), [])
  const loadExport = useCallback(() => fetchJson('/api/setup/export').then(d => setExp(d.text || ''), () => {}), [])
  useEffect(() => {
    fetchJson('/api/setup/mode').then(d => { setMode(d); setAdopterMode(d.mode) }, e => { if (!gone(e)) setFailed(true) })
    fetchJson('/api/setup/preset').then(setPreset, () => {})
    loadAdopters('')
    loadExport()
  }, [loadAdopters, loadExport])

  const saveMode = async () => {
    setBusy(true); setModeError(''); setSaved(false)
    try {
      const { r, d } = await send('/api/setup/mode', 'PUT', { mode: draftMode || (mode && mode.mode) })
      if (gone(r)) return
      if (r.ok) { setMode(d); setDraftMode(''); setSaved(true); loadExport() } else setModeError(refusalWords(r.status, d))
    } catch { setModeError('The dashboard did not answer. Try again.') } finally { setBusy(false) }
  }
  const planPreset = async (id, apply = false) => {
    setBusy(true); setPresetError('')
    try {
      const { r, d } = await send('/api/setup/preset', 'POST', { preset: id, apply })
      if (gone(r)) return
      if (r.ok) { setPlan(d); if (apply) { fetchJson('/api/setup/mode').then(setMode, () => {}); loadExport() } } else setPresetError(refusalWords(r.status, d))
    } catch { setPresetError('The dashboard did not answer. Try again.') } finally { setBusy(false) }
  }
  return {
    mode, preset, adopters, exp, forbidden, failed, draftMode, setDraftMode, adopterMode, draftPreset, setDraftPreset, plan, busy, modeError, presetError, saved,
    saveMode, planPreset, applyPreset: id => planPreset(id, true), onAdopterMode: m => { setAdopterMode(m); loadAdopters(m) },
  }
}

/** The live check: polls the same passive last-seen read the first-agent test uses (first answer fixes the server clock). */
export function useGoverned(enabled = true) {
  const [answer, setAnswer] = useState(null)
  const [error, setError] = useState(false)
  const clock = useRef(0)
  usePolling(async () => {
    try {
      const a = await fetchJson(`/api/connect/last-seen?since=${clock.current}`)
      setError(false)
      if (clock.current === 0) { clock.current = a.server_time || Date.now() / 1000; setAnswer({ ...a, seen: false }); return }
      setAnswer(a)
    } catch (e) { setError(true); throw e }
  }, 2000, [], { enabled: enabled && !(answer && answer.seen) })
  return { answer, error }
}

export function SetupForbidden() {
  return <Alert tone="info" title="Setup needs administrator access" testid="setup-forbidden"><p>Ask an administrator to change the mode, preset or adopters.</p></Alert>
}

export default function Setup() {
  const s = useSetup()
  const g = useGoverned(!s.forbidden)
  if (s.forbidden) return <div className="space-y-5 max-w-3xl" data-testid="setup-page"><PageHeader title="Setup" /><SetupForbidden /></div>
  if (s.failed) return <Alert title="This page could not be loaded" testid="setup-error"><p>Check your connection and reload.</p></Alert>
  if (!s.mode) return <div className="text-sm text-cyan-400 animate-pulse" role="status">Loading…</div>
  return (
    <div className="space-y-5 max-w-3xl" data-testid="setup-page">
      <PageHeader title="Setup" />
      <p className="text-sm text-gray-400">The same settings `aq quickstart` and `aq adopt` use. A change here and the command line give the same result.</p>
      <ModePicker view={s.mode} draft={s.draftMode} onDraft={s.setDraftMode} onSave={s.saveMode} busy={s.busy} error={s.modeError} saved={s.saved} />
      <PresetPanel view={s.preset} draft={s.draftPreset} onDraft={s.setDraftPreset} plan={s.plan} onPlan={s.planPreset} onApply={s.applyPreset} busy={s.busy} error={s.presetError} />
      <AdoptersTable data={s.adopters} mode={s.adopterMode} onMode={s.onAdopterMode} />
      <GovernedPanel answer={g.answer} error={g.error} />
      <SetupExport text={s.exp} />
    </div>
  )
}
