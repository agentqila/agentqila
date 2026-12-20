import { useRef, useState } from 'react'
import Modal from './ds/Modal'
import { Pill } from './ds/Wf'
import { apiFetch } from '../api'
import * as r from '../ds/evalReview'
import * as x from '../ds/evalInterop'
import { Note, Td, Th, readJson, postJson, useEvalGet } from './evalUi'

// Two small dialogs of the Datasets tab (Confident AI parity, task 2b). Export: recent runs as a file for DeepEval or Confident AI;
// nothing is stored. Import: a DeepEval test run file is summarised (counts and means; judge reasons are dropped). Every fixed-set
// field is a dropdown fed by the server's own lists.
const FIELD = 'w-full px-2 py-1.5 rounded bg-black/30 border border-white/15 text-xs text-gray-100'
const LABEL = 'block cc-text-label font-mono text-gray-400 space-y-1'
const GO = 'px-3 py-1.5 rounded border border-cyan-400 text-cyan-200 text-xs disabled:opacity-40'
const WINDOWS = [['24', 'last 24 hours'], ['168', 'last 7 days'], ['720', 'last 30 days'], ['2160', 'last 90 days']]

function download(blob, name) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

// `options` (optional) stands in for GET /api/eval/review/options: tests and previews pass it instead of a fetch.
export function ExportTracesDialog({ onClose, options }) {
  const fetched = useEvalGet(options ? null : '/api/eval/review/options')
  const opts = options ? { data: options } : fetched
  const o = opts.data || {}
  const formats = x.exportFormatChoices(o)
  const tiers = r.tierChoices(o)
  const [f, setF] = useState({ format: '', tier: 'metadata', n: '50', hours: '168', client: '', agent: '', failed_only: false })
  const [msg, setMsg] = useState({ text: '', ok: true })
  const [busy, setBusy] = useState(false)
  const set = k => e => setF(s => ({ ...s, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }))
  const format = f.format || (formats[0] && formats[0].id) || ''
  const submit = async e => {
    e.preventDefault()
    const req = x.exportBody({ ...f, format }, o)
    if (req.error) return setMsg({ text: req.error, ok: false })
    setBusy(true)
    try {
      const res = await apiFetch('/api/eval/export-traces', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(req.body) })
      if (res.ok) {
        const cd = res.headers.get('Content-Disposition') || ''
        const m = /filename="([^"]+)"/.exec(cd)
        download(await res.blob(), m ? m[1] : `aq-traces-${format}.json`)
        setMsg({ text: 'The file was downloaded. Nothing was stored.', ok: true })
      } else {
        const d = await readJson(res)
        setMsg({ text: `${x.exportRefusalText(d)}${(d.reasons || []).length ? ' ' + d.reasons.join(' ') : ''}`, ok: false })
      }
    } catch { setMsg({ text: 'The request failed.', ok: false }) }
    setBusy(false)
  }
  return (
    <Modal title="Export runs for DeepEval or Confident AI" onClose={onClose} testid="export-traces-dialog" wide
      description="Samples recent runs of this workspace into a file you upload to DeepEval or Confident AI. Nothing is saved here.">
      <form onSubmit={submit} className="p-5 space-y-3 text-xs text-gray-300" data-testid="export-traces-form">
        <label className={LABEL}>Format
          <select aria-label="Export format" value={format} onChange={set('format')} className={FIELD} data-testid="export-format">
            {formats.map(c => <option key={c.id} value={c.id}>{c.label}</option>)}
          </select>
        </label>
        <fieldset className="space-y-2" data-testid="export-tier-choice">
          <legend className="cc-text-label font-mono text-gray-400">What each test case holds</legend>
          {tiers.map(t => (
            <label key={t.id} className={`block rounded border px-3 py-2 space-y-1 ${f.tier === t.id ? 'border-cyan-400/60 bg-cyan-500/[0.06]' : 'border-white/10'} ${t.allowed ? '' : 'opacity-70'}`} data-testid={`export-tier-${t.id}`}>
              <span className="flex items-center gap-2 text-gray-100 font-bold">
                <input type="radio" name="export-tier" value={t.id} checked={f.tier === t.id} disabled={!t.allowed} onChange={set('tier')} aria-label={t.title} />
                {t.title}{t.id === 'metadata' ? <Pill tone="ok">no text kept</Pill> : <Pill tone={t.allowed ? 'warn' : 'plain'}>{t.allowed ? 'text, scrubbed' : 'not allowed here'}</Pill>}
              </span>
              <span className="block text-gray-400">{t.body}</span>
              {!t.allowed ? <span className="block text-amber-300 font-mono cc-text-label" data-testid="export-tier-reasons">{t.reasons.join(' ')}</span> : null}
            </label>
          ))}
        </fieldset>
        <div className="grid sm:grid-cols-4 gap-3">
          <label className={LABEL}>Time window<select aria-label="Time window" value={f.hours} onChange={set('hours')} className={FIELD}>{WINDOWS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></label>
          <label className={LABEL}>Runs (up to {r.MAX_TRACES})<input aria-label="Runs to export" type="number" min="1" max={r.MAX_TRACES} value={f.n} onChange={set('n')} className={FIELD} /></label>
          <label className={LABEL}>Client<select aria-label="Client" value={f.client} onChange={set('client')} className={FIELD}><option value="">any client</option>{(o.clients || []).map(c => <option key={c} value={c}>{c}</option>)}</select></label>
          <label className={LABEL}>Agent<select aria-label="Agent" value={f.agent} onChange={set('agent')} className={FIELD}><option value="">any agent</option>{(o.agents || []).map(c => <option key={c} value={c}>{c}</option>)}</select></label>
        </div>
        <label className="flex items-center gap-2 text-gray-300"><input type="checkbox" checked={f.failed_only} onChange={set('failed_only')} aria-label="Failed runs only" /> Failed runs only</label>
        <Note>Each test case is named after its run, so uploading again does not duplicate it. This action is audit-logged.</Note>
        <div className="flex items-center gap-3 flex-wrap">
          <button type="submit" className={GO} disabled={busy || formats.length === 0} data-testid="export-traces-submit">{busy ? 'Preparing…' : 'Download file'}</button>
          <button type="button" className="px-3 py-1.5 rounded border border-white/15 text-gray-300 text-xs" onClick={onClose}>Close</button>
        </div>
        {msg.text ? <p role="status" data-testid="export-traces-result" className={msg.ok ? 'text-gray-300' : 'text-red-300'}>{msg.text}</p> : null}
      </form>
    </Modal>
  )
}

export function ImportRunDialog({ onClose }) {
  const [msg, setMsg] = useState({ text: '', ok: true })
  const [summary, setSummary] = useState(null)
  const [busy, setBusy] = useState(false)
  const input = useRef(null)
  const onFile = async e => {
    const file = e.target.files && e.target.files[0]
    if (!file) return
    setSummary(null)
    setBusy(true)
    let body
    try { body = JSON.parse(await file.text()) } catch { setBusy(false); return setMsg({ text: 'That file is not valid JSON.', ok: false }) }
    const res = await postJson('/api/eval/import-run', body)
    setBusy(false)
    if (res.ok) { setSummary(res.data); setMsg({ text: x.importHeadline(res.data), ok: true }) }
    else setMsg({ text: res.data.message || res.data.error || 'The run was refused.', ok: false })
  }
  const rows = x.importSummaryRows(summary)
  return (
    <Modal title="Import a DeepEval run" onClose={onClose} testid="import-run-dialog" wide
      description="Reads a DeepEval test run file and shows what it holds. Nothing is stored; use the CLI to gate or compare it (eval gate --candidate deepeval:FILE).">
      <div className="p-5 space-y-3 text-xs text-gray-300" data-testid="import-run-form">
        <label className={LABEL}>DeepEval test run file (.json)
          <input ref={input} type="file" accept="application/json,.json" aria-label="DeepEval test run file" onChange={onFile} className={FIELD} data-testid="import-run-file" />
        </label>
        {busy ? <p role="status">Reading…</p> : null}
        {msg.text ? <p role="status" data-testid="import-run-result" className={msg.ok ? 'text-gray-300' : 'text-red-300'}>{msg.text}</p> : null}
        {rows.length > 0 && (
          <table className="w-full" data-testid="import-run-table">
            <thead><tr><Th>Metric</Th><Th>Scored</Th><Th>No score</Th><Th>Mean</Th></tr></thead>
            <tbody>{rows.map(m => <tr key={m.metric} className="border-t border-cc-border"><Td>{m.metric}{m.inverted ? ' (1 - score)' : ''}</Td><Td>{m.scored}</Td><Td>{m.unscored}</Td><Td>{m.mean}</Td></tr>)}</tbody>
          </table>
        )}
        <div><button type="button" className="px-3 py-1.5 rounded border border-white/15 text-gray-300 text-xs" onClick={onClose}>Close</button></div>
      </div>
    </Modal>
  )
}
