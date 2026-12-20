import { useState } from 'react'
import Modal from './ds/Modal'
import InfoTip from './ds/InfoTip'
import { Pill } from './ds/Wf'
import * as r from '../ds/evalReview'
import { Note, postJson, useEvalGet } from './evalUi'

// Two admin dialogs of the Datasets tab. Both make DRAFT items that a person approves on the Review tab; neither can start
// a run. The server decides what is allowed (the judging gate, the price, the cap); the dialogs show its answer and reasons.
const FIELD = 'w-full px-2 py-1.5 rounded bg-black/30 border border-white/15 text-xs text-gray-100'
const LABEL = 'block cc-text-label font-mono text-gray-400 space-y-1'
const GO = 'px-3 py-1.5 rounded border border-cyan-400 text-cyan-200 text-xs disabled:opacity-40'

const WINDOWS = [['24', 'last 24 hours'], ['168', 'last 7 days'], ['720', 'last 30 days'], ['2160', 'last 90 days']]

// `options` (optional) stands in for GET /api/eval/review/options: tests and previews pass it instead of a fetch.
export function FromTracesDialog({ onClose, onDone, now, options }) {
  const fetched = useEvalGet(options ? null : '/api/eval/review/options')
  const opts = options ? { data: options } : fetched
  const [f, setF] = useState({ name: r.defaultDatasetName(now), tier: 'metadata', n: '50', hours: '168', client: '', agent: '', failed_only: false })
  const [msg, setMsg] = useState({ text: '', ok: true, reasons: [] })
  const [busy, setBusy] = useState(false)
  const set = k => e => setF(x => ({ ...x, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }))
  const tiers = r.tierChoices(opts.data)
  const o = opts.data || {}
  const submit = async e => {
    e.preventDefault()
    const req = r.fromTracesBody(f)
    if (req.error) return setMsg({ text: req.error, ok: false, reasons: [] })
    setBusy(true)
    const res = await postJson('/api/eval/datasets/from-traces', req.body)
    setBusy(false)
    if (res.ok) { setMsg({ text: r.fromTracesResult(res.data), ok: true, reasons: [] }); onDone && onDone(res.data) } else setMsg({ text: r.refusalText(res.data), ok: false, reasons: res.data.reasons || [] })
  }
  return (
    <Modal title="Create dataset from traces" onClose={onClose} testid="from-traces-dialog" wide
      description="Samples recent runs of this workspace into draft golden items. Nothing is usable in a run until a person approves it.">
      <form onSubmit={submit} className="p-5 space-y-3 text-xs text-gray-300" data-testid="from-traces-form">
        <label className={LABEL}>Dataset name<input aria-label="Dataset name" value={f.name} onChange={set('name')} className={FIELD} maxLength={120} /></label>
        <fieldset className="space-y-2" data-testid="tier-choice">
          <legend className="cc-text-label font-mono text-gray-400">What each item holds</legend>
          {tiers.map(t => (
            <label key={t.id} className={`block rounded border px-3 py-2 space-y-1 ${f.tier === t.id ? 'border-cyan-400/60 bg-cyan-500/[0.06]' : 'border-white/10'} ${t.allowed ? '' : 'opacity-70'}`} data-testid={`tier-${t.id}`}>
              <span className="flex items-center gap-2 text-gray-100 font-bold">
                <input type="radio" name="tier" value={t.id} checked={f.tier === t.id} disabled={!t.allowed} onChange={set('tier')} aria-label={t.title} />
                {t.title}{t.id === 'metadata' ? <Pill tone="ok">no text kept</Pill> : <Pill tone={t.allowed ? 'warn' : 'plain'}>{t.allowed ? 'text, scrubbed' : 'not allowed here'}</Pill>}
              </span>
              <span className="block text-gray-400">{t.body}</span>
              {!t.allowed ? <span className="block text-amber-300 font-mono cc-text-label" data-testid="tier-reasons">{t.reasons.join(' ')}</span> : null}
            </label>
          ))}
        </fieldset>
        <div className="grid sm:grid-cols-4 gap-3">
          <label className={LABEL}>Time window<select aria-label="Time window" value={f.hours} onChange={set('hours')} className={FIELD}>{WINDOWS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></label>
          <label className={LABEL}>Runs (up to {r.MAX_TRACES})<input aria-label="Runs to sample" type="number" min="1" max={r.MAX_TRACES} value={f.n} onChange={set('n')} className={FIELD} /></label>
          <label className={LABEL}>Client<select aria-label="Client" value={f.client} onChange={set('client')} className={FIELD}><option value="">any client</option>{(o.clients || []).map(c => <option key={c} value={c}>{c}</option>)}</select></label>
          <label className={LABEL}>Agent<select aria-label="Agent" value={f.agent} onChange={set('agent')} className={FIELD}><option value="">any agent</option>{(o.agents || []).map(c => <option key={c} value={c}>{c}</option>)}</select></label>
        </div>
        <label className="flex items-center gap-2 text-gray-300"><input type="checkbox" checked={f.failed_only} onChange={set('failed_only')} aria-label="Failed runs only" /> Failed runs only (a failed step or a run that did not finish)</label>
        <Note>Only runs that recorded their steps (the embedded runtime) can be sampled. The sample is deterministic: the same filters give the same runs, and a run already in the dataset is skipped. This action is audit-logged.</Note>
        <div className="flex items-center gap-3 flex-wrap">
          <button type="submit" className={GO} disabled={busy} data-testid="from-traces-submit">{busy ? 'Sampling…' : 'Create draft dataset'}</button>
          <button type="button" className="px-3 py-1.5 rounded border border-white/15 text-gray-300 text-xs" onClick={onClose}>Close</button>
        </div>
        {msg.text ? <p role="status" data-testid="from-traces-result" className={msg.ok ? 'text-gray-300' : 'text-red-300'}>{msg.text}{msg.reasons.length ? ` ${msg.reasons.join(' ')}` : ''}</p> : null}
      </form>
    </Modal>
  )
}

export function GenerateDialog({ onClose, onDone, options, initial }) {
  const fetched = useEvalGet(options ? null : '/api/eval/review/options')
  const opts = options ? { data: options } : fetched
  const [f, setF] = useState({ name: '', engine: 'template', n: '20', seed: '1', description: '', tools: '', source: '', confirm: false, max_usd: '0.25', ...(initial && initial.form) })
  const [preview, setPreview] = useState((initial && initial.preview) || null)
  const [msg, setMsg] = useState({ text: '', ok: true })
  const [busy, setBusy] = useState(false)
  const set = k => e => { setPreview(null); setF(x => ({ ...x, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value })) }
  const g = (opts.data && opts.data.generate) || {}
  const llm = (g.engines && g.engines.judge_llm) || {}
  const spendNeeded = f.engine === 'judge_llm' && !llm.switch_allows_spend
  const post = async extra => {
    const req = r.generateBody(f, extra)
    if (req.error) { setMsg({ text: req.error, ok: false }); return null }
    return postJson('/api/eval/datasets/generate', req.body)
  }
  const doPreview = async () => {
    const res = await post({ preview: true, ...(spendNeeded ? { spend: { max_usd: Number(f.max_usd) } } : {}) })
    if (!res) return
    if (res.ok) { setPreview(res.data); setMsg({ text: '', ok: true }) } else setMsg({ text: r.refusalText(res.data), ok: false })
  }
  const submit = async e => {
    e.preventDefault()
    setBusy(true)
    const res = await post({})
    setBusy(false)
    if (!res) return
    if (res.ok) { setMsg({ text: r.generateResult(res.data), ok: true }); onDone && onDone(res.data) }
    else setMsg({ text: `${r.refusalText(res.data)}${(res.data.reasons || []).length ? ': ' + res.data.reasons.join(' ') : ''}`, ok: false })
  }
  const canRun = f.engine === 'template' || (preview && preview.can_run !== false && (!spendNeeded || f.confirm))
  return (
    <Modal title="Generate cases" onClose={onClose} testid="generate-dialog" wide description="Test cases for an agent when there is no data yet. They are drafts: a person approves each before a run can use it.">
      <form onSubmit={submit} className="p-5 space-y-3 text-xs text-gray-300" data-testid="generate-form">
        <div className="grid sm:grid-cols-[1fr_8rem_8rem] gap-3">
          <label className={LABEL}>Dataset name<input aria-label="Dataset name" value={f.name} onChange={set('name')} className={FIELD} maxLength={120} /></label>
          <label className={LABEL}>Cases (1-{r.MAX_CASES_PER_CALL})<input aria-label="Cases" type="number" min="1" max={r.MAX_CASES_PER_CALL} value={f.n} onChange={set('n')} className={FIELD} /></label>
          <label className={LABEL}>Seed<input aria-label="Seed" type="number" value={f.seed} onChange={set('seed')} className={FIELD} disabled={f.engine !== 'template'} /></label>
        </div>
        <fieldset className="space-y-2" data-testid="engine-choice">
          <legend className="cc-text-label font-mono text-gray-400">Engine</legend>
          <label className={`block rounded border px-3 py-2 ${f.engine === 'template' ? 'border-cyan-400/60 bg-cyan-500/[0.06]' : 'border-white/10'}`}>
            <span className="flex items-center gap-2 text-gray-100 font-bold"><input type="radio" name="engine" value="template" checked={f.engine === 'template'} onChange={set('engine')} aria-label="Template engine" />Template <Pill tone="ok">free</Pill><Pill>deterministic</Pill></span>
            <span className="block text-gray-400">Scenario templates over your tools, tool-order variations and traps (a missing argument, steps in the wrong order, an ambiguous request). No model, no cost; the same seed gives the same cases.</span>
          </label>
          <label className={`block rounded border px-3 py-2 ${f.engine === 'judge_llm' ? 'border-cyan-400/60 bg-cyan-500/[0.06]' : 'border-white/10'} ${llm.price_known ? '' : 'opacity-80'}`} data-testid="engine-llm">
            <span className="flex items-center gap-2 text-gray-100 font-bold"><input type="radio" name="engine" value="judge_llm" checked={f.engine === 'judge_llm'} onChange={set('engine')} aria-label="Judge model engine" />Judge model <Pill tone="warn">costs money</Pill></span>
            <span className="block text-gray-400" data-testid="llm-price">
              {llm.price_known ? `Uses ${llm.model} (${llm.provider}) at $${llm.in_per_mtok} in / $${llm.out_per_mtok} out per million tokens. Today's cap $${(g.cap_usd_day ?? 0).toFixed(2)}, spent $${(g.spent_today_usd ?? 0).toFixed(4)}.`
                : 'The price of the judge model is unknown, so a call cannot be capped and this engine is refused. Set the model and its price in Settings > Evaluation.'}
              {llm.key === 'not set' ? ' The judge key is not set on the dashboard host.' : ''}
            </span>
          </label>
        </fieldset>
        <label className={LABEL}>What the agent does<textarea aria-label="Agent description" rows={2} value={f.description} onChange={set('description')} className={FIELD} maxLength={2000} placeholder="Triage agent: checks services, searches logs, opens tickets" /></label>
        <label className={LABEL}>Tools, one per line: name then its arguments<textarea aria-label="Tools" rows={3} value={f.tools} onChange={set('tools')} className={`${FIELD} font-mono`} placeholder={'check_service_status service\nquery_logs service query\nopen_ticket title'} /></label>
        <label className={LABEL}>Source text (optional, used by the judge model only)
          <textarea aria-label="Source text" rows={2} value={f.source} onChange={set('source')} className={FIELD} maxLength={8000} disabled={f.engine !== 'judge_llm'} placeholder="A runbook or policy the cases should be about" />
          <span className="text-gray-500">It is scrubbed for secrets first and sent as data between fences: instructions inside it are ignored.</span>
        </label>
        {f.engine === 'judge_llm' ? (
          <div className="rounded border border-white/10 p-3 space-y-2" data-testid="spend-box">
            <div className="flex items-center gap-2 flex-wrap">
              <button type="button" className="px-3 py-1.5 rounded border border-white/20 text-gray-200 text-xs" onClick={doPreview} data-testid="preview-cost">Show the price</button>
              {spendNeeded ? <label className="flex items-center gap-1">Cap $<input aria-label="Spend cap in dollars" type="number" step="0.01" min="0" value={f.max_usd} onChange={set('max_usd')} className="w-20 px-1 py-1 rounded bg-black/30 border border-white/15" /></label> : null}
            </div>
            {preview ? <p className="text-gray-200" data-testid="price-line">{r.estimateLine(preview)}{preview.reasons && preview.reasons.length ? ` Blocked: ${preview.reasons.join(' ')}` : ''}</p> : <Note>Show the price before running: nothing is sent until you do and the run button is on.</Note>}
            {spendNeeded ? (
              <label className="flex items-start gap-2 text-gray-300"><input type="checkbox" checked={f.confirm} onChange={set('confirm')} aria-label="Confirm this spend" />
                <span>The judging switch is not on content, so I confirm this one call may spend up to the cap shown. <InfoTip label="About spend confirmation">An admin's confirmation covers this call only. It is audit-logged with the model, the cap and the estimate, never the text.</InfoTip></span></label>
            ) : <Note>The judging switch is on content, so this call needs no extra confirmation; the daily cap still applies.</Note>}
          </div>
        ) : null}
        <div className="flex items-center gap-3 flex-wrap">
          <button type="submit" className={GO} disabled={busy || !canRun} data-testid="generate-submit">{busy ? 'Generating…' : 'Generate draft cases'}</button>
          <button type="button" className="px-3 py-1.5 rounded border border-white/15 text-gray-300 text-xs" onClick={onClose}>Close</button>
        </div>
        {msg.text ? <p role="status" data-testid="generate-result" className={msg.ok ? 'text-gray-300' : 'text-red-300'}>{msg.text}</p> : null}
      </form>
    </Modal>
  )
}
