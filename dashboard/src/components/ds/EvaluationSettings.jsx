import React, { useState } from 'react'
import useLoad from './useLoad'
import ConfirmDialog from './ConfirmDialog'
import { Pill } from './Wf'
import QualityThresholds from './QualityThresholds'
import CoverageSettings from './CoverageSettings'
import PipelineStatus from './PipelineStatus'
import InstanceSettingEditor from '../../pages/settings/InstanceSettingEditor'
import { apiFetch } from '../../api'
import { fetchJson, errText } from '../../runsShared'
import { mergeInstance } from '../../ds/instanceSettings'
import * as v from '../../ds/evaluationJudging'

const FIELD = 'bg-transparent border border-white/20 rounded px-2 py-1 text-xs text-gray-100 disabled:opacity-50'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed'
const LBL = 'grid grid-cols-[13rem_1fr] gap-3 items-center text-xs text-gray-300 py-1'

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined })
  let j = null
  try { j = await r.json() } catch (_) { j = null }
  return { ok: r.ok, status: r.status, body: j }
}

function Field({ label, children, hint }) {
  return (
    <label className={LBL}>
      <span>{label}{hint ? <span className="block cc-text-label text-gray-500">{hint}</span> : null}</span>
      <span className="flex items-center gap-2 flex-wrap">{children}</span>
    </label>
  )
}

// Settings > Evaluation: the judging switch (off | metadata | content), the judge, today's spend, the one-call judge test and the
// clarity judge's health. Shared mode shows it as a workspace tab, local mode as its own page. The server decides every gate.
export default function EvaluationSettings() {
  const [state, reload] = useLoad(() => fetchJson('/api/settings/evaluation'), [])
  const [platform] = useLoad(() => fetchJson('/api/platform/status'), [], { soft: null })
  const [inst, setInst] = useState(null)
  useLoad(() => fetchJson('/api/settings/instance').then(b => { setInst(mergeInstance(b)); return b }), [], { soft: null })
  const [draft, setDraft] = useState({})
  const [errors, setErrors] = useState([])
  const [busy, setBusy] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const [test, setTest] = useState(null)
  const [testing, setTesting] = useState(false)
  const view = state.data
  if (state.error && !view) return <div className="text-xs text-red-400 font-mono" role="alert">Could not load the evaluation settings: {state.error}</div>
  if (!view) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading evaluation settings…</div>

  const items = v.itemsByName(view)
  const cur = v.currentValues(view, draft)
  const can = !!view.can_edit
  const locked = n => !can || !!(items[n] && items[n].locked)
  const set = (n, val) => { setDraft(d => ({ ...d, [n]: val })); setErrors([]) }
  const changes = v.draftChanges(view, draft)
  const problem = v.draftProblem(view, draft)
  const toContent = changes.evaluation_judging === 'content'
  const provider = cur.judge_provider
  const apply = async () => {
    setBusy(true); setErrors([])
    const r = await send('PUT', '/api/settings/evaluation', { values: changes })
    setBusy(false)
    if (r.ok) { setDraft({}); reload(); return }
    setErrors((r.body && (r.body.errors || [r.body.error])) || [`Refused (HTTP ${r.status})`])
  }
  const runTest = async () => {
    setTesting(true); setTest(null)
    try {
      const r = await send('POST', '/api/eval/judge/test')
      setTest(r.ok && r.body ? r.body : { ok: false, error: (r.body && (r.body.error || r.body.reason)) || `HTTP ${r.status}` })
    } catch (e) { setTest({ ok: false, error: errText(e) }) }
    setTesting(false)
  }
  const spend = view.spend || {}
  const pct = spend.cap_usd ? Math.min(100, Math.round(((spend.today_usd || 0) / spend.cap_usd) * 100)) : 0
  const clarity = platform.data && platform.data.clarity_judge
  const blk = v.blockers(view)
  const metrics = String(cur.metrics || '').split(',').filter(Boolean)

  return (
    <div className="space-y-4 max-w-3xl" data-testid="evaluation-settings">
      <section className="glass-card p-4 space-y-3" aria-label="Evaluation judging">
        <h3 className="text-sm font-bold text-white">Evaluation judging</h3>
        <Field label="Mode" hint="Default: metadata only">
          <select aria-label="Evaluation judging" className={FIELD} value={cur.evaluation_judging} disabled={locked('evaluation_judging')} onChange={e => set('evaluation_judging', e.target.value)}>
            {v.MODES.map(m => <option key={m} value={m}>{v.MODE_LABEL[m]}</option>)}
          </select>
          {items.evaluation_judging && items.evaluation_judging.locked ? <Pill tone="warn" title="An environment variable sets this">Set by environment variable</Pill> : null}
          {items.evaluation_judging && items.evaluation_judging.clamped ? <Pill tone="warn">Lowered by the organisation ceiling ({view.ceiling})</Pill> : null}
        </Field>
        <div className="grid gap-2 md:grid-cols-3" data-testid="mode-explain">
          {v.MODES.map(m => (
            <div key={m} className={`rounded border p-2 cc-text-label leading-relaxed ${cur.evaluation_judging === m ? 'border-cyan-400/50 bg-cyan-500/5' : 'border-white/10'}`}>
              <div className="font-bold text-gray-100 mb-1">{v.MODE_LABEL[m]}</div>
              <p className="text-gray-300">{v.MODE_TEXT[m].what}</p>
              <dl className="mt-1 space-y-0.5 text-gray-400">
                <div><dt className="inline font-semibold text-gray-300">Stored: </dt><dd className="inline">{v.MODE_TEXT[m].stored}</dd></div>
                <div><dt className="inline font-semibold text-gray-300">Leaves the machine: </dt><dd className="inline">{v.MODE_TEXT[m].leaves}</dd></div>
                <div><dt className="inline font-semibold text-gray-300">Cost: </dt><dd className="inline">{v.MODE_TEXT[m].cost}</dd></div>
              </dl>
            </div>
          ))}
        </div>
        <p className="text-xs text-gray-300" data-testid="running-line">{v.runningLine(view)}</p>
        {(cur.evaluation_judging === 'content' || view.wanted === 'content') && blk.length ? (
          <ul className="text-xs text-amber-300 list-disc pl-5" data-testid="content-blockers" aria-label="Why content judging is not available">{blk.map(b => <li key={b}>{b}</li>)}</ul>
        ) : null}
      </section>

      <section className="glass-card p-4 space-y-1" aria-label="Judge">
        <h3 className="text-sm font-bold text-white mb-1">Judge</h3>
        <Field label="Provider">
          <select aria-label="Judge provider" className={FIELD} value={provider} disabled={locked('judge_provider')} onChange={e => set('judge_provider', e.target.value)}>
            {(items.judge_provider.options || []).map(o => <option key={o} value={o}>{v.PROVIDER_LABEL[o] || o}</option>)}
          </select>
        </Field>
        <Field label="Model" hint={provider === 'anthropic' ? 'Only models with a known price' : 'Name as the service expects it'}>
          {provider === 'anthropic' ? (
            <select aria-label="Judge model" className={FIELD} value={cur.judge_model} disabled={locked('judge_model')} onChange={e => set('judge_model', e.target.value)}>
              {[...new Set([...(view.anthropic_models || []), cur.judge_model])].map(m => <option key={m} value={m}>{m}</option>)}
            </select>
          ) : <input type="text" aria-label="Judge model" className={`${FIELD} w-64`} value={cur.judge_model} disabled={locked('judge_model')} onChange={e => set('judge_model', e.target.value)} />}
        </Field>
        {provider !== 'anthropic' ? (
          <Field label="Base URL" hint={provider === 'local_ollama' ? `Default ${v.BASE_URL.local_ollama}` : 'Required'}>
            <input type="text" aria-label="Judge base URL" className={`${FIELD} w-72`} value={cur.judge_base_url} placeholder="https://host" disabled={locked('judge_base_url')} onChange={e => set('judge_base_url', e.target.value)} />
          </Field>
        ) : null}
        {provider === 'openai_compatible' ? (
          <Field label="Price, USD per million tokens" hint="Needed: the daily cap cannot be enforced without it">
            <input type="number" aria-label="Price in" className={`${FIELD} w-24`} min="0" step="0.01" placeholder="in" value={cur.judge_price_in} disabled={locked('judge_price_in')} onChange={e => set('judge_price_in', e.target.value)} />
            <input type="number" aria-label="Price out" className={`${FIELD} w-24`} min="0" step="0.01" placeholder="out" value={cur.judge_price_out} disabled={locked('judge_price_out')} onChange={e => set('judge_price_out', e.target.value)} />
          </Field>
        ) : (
          <Field label="Price, USD per million tokens">
            <span className="font-mono">{view.price.known ? `${view.price.in_per_mtok} in / ${view.price.out_per_mtok} out` : 'not known: content judging is refused'}</span>
          </Field>
        )}
        {provider !== 'local_ollama' ? (
          <Field label="Key: environment variable" hint="The name only; the key is never stored or shown">
            <input type="text" aria-label="Key environment variable" className={`${FIELD} w-56`} value={cur.judge_key_env} disabled={locked('judge_key_env')} onChange={e => set('judge_key_env', e.target.value)} />
            <Pill tone={view.key.state === 'set' ? 'ok' : 'warn'}>{view.key.env}: {view.key.state}</Pill>
          </Field>
        ) : null}
        <Field label="Sample rate" hint="Percent of sessions, 0 to 10">
          <input type="number" aria-label="Sample rate" className={`${FIELD} w-24`} min={items.sample_rate.min} max={items.sample_rate.max} step="0.5" value={cur.sample_rate} disabled={locked('sample_rate')} onChange={e => set('sample_rate', e.target.value)} />
        </Field>
        <Field label="Daily cap, USD" hint="Per UTC day, 0 to 25">
          <input type="number" aria-label="Daily cap" className={`${FIELD} w-24`} min={items.daily_cap_usd.min} max={items.daily_cap_usd.max} step="0.25" value={cur.daily_cap_usd} disabled={locked('daily_cap_usd')} onChange={e => set('daily_cap_usd', e.target.value)} />
        </Field>
        <fieldset className={LBL} disabled={locked('metrics')}>
          <legend className="sr-only">Agent metrics to judge</legend>
          <span>Metrics to judge<span className="block cc-text-label text-gray-500">A plan is needed for plan adherence</span></span>
          <span className="flex gap-3 flex-wrap" role="group" aria-label="Agent metrics to judge">
            {(items.metrics.options || []).map(m => (
              <label key={m} className="inline-flex items-center gap-1">
                <input type="checkbox" checked={metrics.includes(m)} onChange={e => set('metrics', (e.target.checked ? [...metrics, m] : metrics.filter(x => x !== m)).join(','))} />
                {v.METRIC_LABEL[m] || m}
              </label>
            ))}
          </span>
        </fieldset>
        <div className="flex items-center gap-2 pt-2 flex-wrap">
          <button type="button" className={BTN} disabled={!can || busy || !Object.keys(changes).length || !!problem}
            onClick={() => (toContent ? setConfirm(true) : apply())}>Save changes</button>
          {Object.keys(draft).length ? <button type="button" className={BTN} onClick={() => { setDraft({}); setErrors([]) }}>Discard</button> : null}
          {!can ? <span className="cc-text-label text-gray-400">Changing this needs workspace admin and the config privilege.</span> : null}
          {problem && Object.keys(changes).length ? <span className="cc-text-label text-amber-300" role="status">{problem}</span> : null}
        </div>
        {errors.length ? <ul className="text-xs text-red-300 list-disc pl-5" role="alert" data-testid="save-errors">{errors.map(e => <li key={e}>{e}</li>)}</ul> : null}
      </section>

      <section className="glass-card p-4 space-y-2" aria-label="Spend and last run">
        <h3 className="text-sm font-bold text-white">Spend and last run</h3>
        <div className="text-xs text-gray-300 font-mono" data-testid="spend-line">
          {spend.today_usd == null ? 'Today: spend could not be read' : `Today (UTC): $${spend.today_usd.toFixed(4)} of $${(spend.cap_usd ?? 0).toFixed(2)} cap`}
        </div>
        <div className="h-1.5 rounded bg-white/10 max-w-xs" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100} aria-label="Spend against the daily cap"><div className="h-1.5 rounded bg-cyan-400/60" style={{ width: `${pct}%` }} /></div>
        <p className="text-xs text-gray-300" data-testid="last-run">{v.lastRunLine(view.last_run)}</p>
        <p className="cc-text-label text-gray-500">Finished runs are evaluated as they end (see Coverage and Pipeline below), only while the effective mode is content. The sample rate and daily cap above belong to the retired 15-minute batch.</p>
      </section>

      <CoverageSettings />
      <PipelineStatus canEdit={can} />

      <QualityThresholds />

      <section className="glass-card p-4 space-y-2" aria-label="Judge health">
        <h3 className="text-sm font-bold text-white">Judge health</h3>
        <div className="flex items-center gap-2 flex-wrap">
          <button type="button" className={BTN} disabled={!can || testing} onClick={runTest}>{testing ? 'Testing…' : 'Test judge'}</button>
          <span className="cc-text-label text-gray-400">One tiny call (at most 24 output tokens, a fixed word, no stored content). Costs a fraction of a cent.</span>
        </div>
        {test ? <p className={`text-xs font-mono ${test.ok ? 'text-emerald-300' : 'text-amber-300'}`} role="status" data-testid="test-result">{v.testLine(test)}</p> : null}
        <p className="text-xs text-gray-300" data-testid="clarity-line">{v.clarityLine(clarity)}</p>
        {inst ? (
          <div className="space-y-2 pt-1" data-testid="instance-eval-settings">
            {['CC_CLARITY_JUDGE_URL', 'CC_CLARITY_JUDGE_MODEL', 'CC_CLARITY_JUDGE_TIMEOUT_S', 'CC_EVAL_JUDGING_CEILING'].filter(n => inst[n]).map(n => (
              <div key={n} className="grid grid-cols-[13rem_1fr] gap-3 items-start text-xs text-gray-300">
                <span>{inst[n].label}<span className="block cc-text-label text-gray-500">Applies {inst[n].applies === 'live' ? 'at once' : 'after a restart'}; installation-wide</span></span>
                <InstanceSettingEditor item={inst[n]} onSaved={b => setInst(mergeInstance(b))} />
              </div>
            ))}
          </div>
        ) : null}
      </section>

      {confirm ? (
        <ConfirmDialog title="Judge a sample of real sessions?" confirmLabel="Turn on content judging"
          body={(
            <div className="space-y-2" data-testid="confirm-lines">
              {v.confirmLines(view, draft).map(l => <p key={l.k}><span className="font-semibold text-white">{l.k}: </span>{l.t}</p>)}
            </div>
          )}
          onConfirm={async () => { await apply() }} onClose={() => setConfirm(false)} />
      ) : null}
    </div>
  )
}
