import { useId, useState } from 'react'
import DialogLayer from '../../components/ds/DialogLayer'
import Alert from '../../components/ds/Alert'
import { Pill } from '../../components/ds/Wf'
import { cardFacts, canSave, deadLine, draftBody, draftLines, draftPassed, runLine, testHint } from '../../ds/integrationsGallery'
import { countsLine, healthOf, presetFields, testLine } from '../../ds/integrations'

// Side drawers for Admin > Integrations: guided setup of one preset, and the detail of one connector. They only call
// the /api/connectors routes (send) and word what Rust answered; a secret is only ever a reference (env:NAME or file:/path).

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 placeholder:text-gray-500 focus:outline-none focus:border-cyan-500/40'
const BTN = 'px-3 py-1.5 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 border border-white/10'
const PRIMARY = 'px-3 py-1.5 rounded bg-cyan-500/25 border border-cyan-500/40 text-cyan-100 text-xs hover:bg-cyan-500/35 disabled:opacity-50'
const TONE = { ok: 'text-emerald-300', warn: 'text-amber-200', bad: 'text-red-300' }

function Drawer({ title, onClose, children, testid }) {
  const tid = useId()
  return (
    <DialogLayer onClose={onClose}>
      <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-modal="true" aria-labelledby={tid} data-testid={testid}>
        <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={onClose} />
        <div data-dialog-panel tabIndex={-1} className="relative w-full max-w-xl h-full overflow-y-auto bg-[#0d1117] border-l border-white/20 shadow-2xl">
          <div className="flex items-center justify-between px-5 py-3 border-b border-white/10 sticky top-0 bg-[#0d1117] z-10">
            <h2 id={tid} className="text-sm font-bold text-white">{title}</h2>
            <button type="button" onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-gray-200 p-1">&#10005;</button>
          </div>
          <div className="p-5 space-y-4">{children}</div>
        </div>
      </div>
    </DialogLayer>
  )
}

function Lines({ lines }) {
  if (!lines.length) return null
  return <ul className="space-y-1" data-testid="draft-lines">{lines.map((l, i) => <li key={i} className={`text-xs ${TONE[l.tone] || 'text-gray-300'}`}>{l.tone === 'ok' ? 'Pass: ' : l.tone === 'bad' ? 'Problem: ' : 'Note: '}{l.text}</li>)}</ul>
}

/** Guided setup of one preset: fields, Test connection (nothing saved, a marker event only), then Save. */
export function SetupDrawer({ preset, facts, send, onClose, onSaved }) {
  const fields = presetFields(preset)
  const [values, setValues] = useState(() => Object.fromEntries(fields.map(f => [f.name, f.default || ''])))
  const [draft, setDraft] = useState(null)
  const [override, setOverride] = useState(false)
  const [turnOn, setTurnOn] = useState(true)
  const [busy, setBusy] = useState('')
  const [err, setErr] = useState('')
  const set = (name, v) => { setValues(x => ({ ...x, [name]: v })); setDraft(null) }
  const passed = draftPassed(draft)
  const test = async () => {
    setBusy('test'); setErr('')
    try { setDraft(await send('POST', '/api/connectors/draft-test', draftBody(preset, values))) } catch (e) { setErr(e.message || 'The test could not run.') } finally { setBusy('') }
  }
  const save = async () => {
    setBusy('save'); setErr('')
    try {
      const out = await send('POST', '/api/connectors/from-preset', { preset: preset.id, name: String(values.name || preset.title).trim(), values: draftBody(preset, values).values })
      if (turnOn && (passed || override)) {
        try { await send('POST', `/api/connectors/${encodeURIComponent(out.connector.connector_id)}/enable`, {}) } catch (e) { onSaved('Saved, but it could not be turned on: ' + (e.message || 'failed')); return }
        onSaved('Saved and turned on.')
      } else onSaved('Saved. It is off until you turn it on.')
    } catch (e) { setErr(e.message || 'It could not be saved.'); setBusy('') }
  }
  return (
    <Drawer title={`Set up ${preset.title}`} onClose={onClose} testid="setup-drawer">
      <p className="text-sm text-gray-200">{preset.sends}</p>
      <dl className="text-xs space-y-1 rounded border border-white/10 p-3 bg-white/[0.02]">
        {facts.reads ? <div><dt className="inline font-bold text-gray-300">What is read: </dt><dd className="inline text-gray-400">{facts.reads}</dd></div> : null}
        <div><dt className="inline font-bold text-gray-300">{facts.reads ? 'Data: ' : 'What leaves: '}</dt><dd className="inline text-gray-400">{facts.leaves}</dd></div>
        <div><dt className="inline font-bold text-gray-300">If it is down: </dt><dd className="inline text-gray-400">{facts.fail}</dd></div>
        <div><dt className="inline font-bold text-gray-300">Target check: </dt><dd className="inline text-gray-400">{facts.egress}</dd></div>
      </dl>
      {facts.permission ? (
        <div className="text-xs space-y-1 rounded border border-amber-400/30 p-3 bg-amber-400/5" data-testid="key-advice" role="note">
          <p><span className="font-bold text-amber-200">Permission needed: </span><span className="text-gray-300">{facts.permission}</span></p>
          <p className="text-gray-400">{facts.keyAdvice}</p>
        </div>
      ) : null}
      <form onSubmit={e => { e.preventDefault(); test() }} className="space-y-3" noValidate>
        {fields.map(f => {
          const id = `setup-${f.name}`
          const ref = f.placeholder
          return (
            <div key={f.name} className="space-y-1">
              <label htmlFor={id} className="block text-xs font-bold text-gray-300">{f.label}{f.required ? <span className="text-red-300" aria-hidden="true"> *</span> : null}</label>
              {f.type === 'select'
                ? <select id={id} className={INPUT} value={values[f.name]} onChange={e => set(f.name, e.target.value)}>{!f.required || !values[f.name] ? <option value="">{f.required ? 'Choose...' : 'Default'}</option> : null}{f.options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select>
                : <input id={id} className={INPUT} type="text" autoComplete="off" spellCheck={false} value={values[f.name]} placeholder={ref} onChange={e => set(f.name, e.target.value)} aria-describedby={`${id}-h`} />}
              <p id={`${id}-h`} className="cc-text-label text-gray-500">{f.help}</p>
            </div>
          )
        })}
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <button type="submit" className={PRIMARY} disabled={!!busy} data-testid="test-connection">{busy === 'test' ? 'Testing...' : 'Test connection'}</button>
          <span className="cc-text-label text-gray-500">{testHint(preset)}</span>
        </div>
      </form>
      {err ? <Alert>{err}</Alert> : null}
      <div aria-live="polite"><Lines lines={draftLines(draft)} /></div>
      <div className="border-t border-white/10 pt-3 space-y-2">
        {!passed ? (
          <label className="flex items-start gap-2 text-xs text-gray-300">
            <input type="checkbox" checked={override} onChange={e => setOverride(e.target.checked)} data-testid="save-anyway" />
            <span>Save without a passing test. Use this when the destination is not reachable from here yet.</span>
          </label>
        ) : null}
        <label className="flex items-center gap-2 text-xs text-gray-300">
          <input type="checkbox" checked={turnOn} onChange={e => setTurnOn(e.target.checked)} /> Turn it on after saving{!passed && !override ? ' (needs a passing test)' : ''}
        </label>
        <div className="flex gap-2">
          <button type="button" className={PRIMARY} disabled={!canSave({ passed, override, busy })} onClick={save} data-testid="save-connector">{busy === 'save' ? 'Saving...' : 'Save'}</button>
          <button type="button" className={BTN} onClick={onClose}>Cancel</button>
        </div>
        {!passed && !override ? <p className="cc-text-label text-gray-500">Save unlocks after the test passes.</p> : null}
      </div>
    </Drawer>
  )
}

/** One connector: status, last error, counters, Test, on/off, dead letters (metadata only) with retry and discard. */
export function DetailDrawer({ c, deadLetters, pullRuns, send, onClose, onChange, onRemove }) {
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState('')
  const h = healthOf(c.health)
  const id = encodeURIComponent(c.connector_id)
  const act = async (fn) => { setBusy(true); try { await fn() } catch (e) { setMsg(e.message || 'failed') } finally { setBusy(false); onChange() } }
  const dead = deadLetters || []
  return (
    <Drawer title={c.name} onClose={onClose} testid="detail-drawer">
      <div className="flex flex-wrap items-center gap-2">
        <Pill tone={h.tone}>{h.text}</Pill>
        <Pill tone="plain">{c.scope_kind === 'org' ? 'Organization' : `Workspace ${c.workspace_id}`}</Pill>
        <Pill tone={c.enabled ? 'ok' : 'plain'}>{c.enabled ? 'On' : 'Off'}</Pill>
      </div>
      <p className="text-xs text-gray-300" data-testid="detail-counts">{countsLine(c.health)}</p>
      {c.health && c.health.last_error_class ? <p className="text-xs text-red-300">Last error: {String(c.health.last_error_class).replace(/_/g, ' ')}</p> : null}
      {c.health && c.health.evidence_may_be_lost ? <p className="text-xs text-amber-200/80" role="note">Events were dropped while this destination was unavailable.</p> : null}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={BTN} disabled={busy} onClick={() => act(async () => { const d = await send('POST', `/api/connectors/${id}/test`, {}); setMsg(testLine(d.result)) })}>Test now</button>
        <button type="button" className={BTN} disabled={busy} onClick={() => act(() => send('POST', `/api/connectors/${id}/${c.enabled ? 'disable' : 'enable'}`, {}))}>{c.enabled ? 'Turn off' : 'Turn on'}</button>
        <button type="button" className={BTN} disabled={busy} onClick={() => onRemove(c)}>Remove</button>
      </div>
      {String(c.kind).startsWith('usage_pull_') ? (
        <section aria-labelledby="pr-h" className="space-y-2 border-t border-white/10 pt-3" data-testid="pull-runs">
          <div className="flex items-center justify-between gap-2">
            <h3 id="pr-h" className="text-xs font-bold text-gray-300">Pull history</h3>
            <button type="button" className={BTN} disabled={busy} data-testid="pull-now"
              onClick={() => act(async () => { const d = await send('POST', `/api/connectors/${id}/pull-now`, {}); const r = d.result || {}; setMsg(r.outcome === 'ok' ? `Pulled ${r.rows} day and model rows.` : r.outcome === 'nothing' ? 'The provider reported nothing for that window.' : `Pull failed: ${String(r.error_class || r.outcome || 'unknown').replace(/_/g, ' ')}.`) })}>Pull now</button>
          </div>
          <p className="cc-text-label text-gray-500">Each run reads complete UTC days and replaces them in Reconciliation, so repeating a run changes nothing. Only counts and an outcome are kept here.</p>
          {(pullRuns || []).length === 0 ? <p className="text-xs text-gray-500">No run yet.</p> : (
            <ul className="space-y-1">{(pullRuns || []).map(r => <li key={r.run_id} className={`text-xs ${r.outcome === 'failed' ? 'text-red-300' : 'text-gray-300'}`}>{runLine(r)}</li>)}</ul>
          )}
        </section>
      ) : null}
      {msg ? <p className="text-xs text-cyan-200" role="status">{msg}</p> : null}
      <section aria-labelledby="dl-h" className="space-y-2 border-t border-white/10 pt-3">
        <h3 id="dl-h" className="text-xs font-bold text-gray-300">Dead letters ({dead.length}{c.health && c.health.dead_lettered > dead.length ? ` of ${c.health.dead_lettered}` : ''})</h3>
        <p className="cc-text-label text-gray-500">Events that were given up on. Only metadata is kept (id, class, error, tries), never the content, so they cannot be replayed. Retry re-tests the destination; for a SIEM sink you can then backfill.</p>
        {dead.length === 0 ? <p className="text-xs text-gray-500" data-testid="no-dead-letters">None.</p> : (
          <ul className="space-y-1">
            {dead.map(d => (
              <li key={d.id} className="flex items-center justify-between gap-2 text-xs text-gray-300">
                <span>{deadLine(d)}</span>
                <button type="button" className={BTN} disabled={busy} onClick={() => act(() => send('DELETE', `/api/connectors/${id}/dead-letters?id=${d.id}`))} aria-label={`Discard ${d.event_id}`}>Discard</button>
              </li>
            ))}
          </ul>
        )}
        {dead.length ? (
          <div className="flex gap-2">
            <button type="button" className={BTN} disabled={busy} onClick={() => act(async () => { const d = await send('POST', `/api/connectors/${id}/dead-letters/retry`, {}); setMsg(testLine(d.result)) })}>Retry (re-test)</button>
            <button type="button" className={BTN} disabled={busy} onClick={() => act(() => send('DELETE', `/api/connectors/${id}/dead-letters`))}>Discard all</button>
          </div>
        ) : null}
      </section>
    </Drawer>
  )
}
