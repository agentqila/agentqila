import { useCallback, useEffect, useState } from 'react'
import { apiFetch } from '../api'
import * as q from '../ds/qualityAb'
import Collapsible from './ds/Collapsible'
import InfoTip from './ds/InfoTip'

const TONE = { ok: 'text-green-400', bad: 'text-red-400', warn: 'text-yellow-400', muted: 'text-gray-400' }

async function readJson(res) {
  try { return await res.json() } catch { return {} }
}

function LevelRow({ l }) {
  return (
    <tr className="border-t border-cc-border">
      <td className="px-3 py-2 font-mono text-xs text-gray-300">{l.level}</td>
      <td className="px-3 py-2 text-xs text-gray-300">{l.n}</td>
      <td className="px-3 py-2 text-xs text-gray-300">{q.points(l.mean_delta_points)}</td>
      <td className="px-3 py-2 text-xs text-gray-400">{q.interval(l)}</td>
      <td className="px-3 py-2 text-xs text-gray-400">{l.tokens_saved_pct}% fewer tokens | {q.savedPerPoint(l)}</td>
      <td className={`px-3 py-2 text-xs ${TONE[q.verdictTone(l.verdict)]}`}>{q.verdictText(l.verdict)}</td>
    </tr>
  )
}

// The harness has its own budget line: quality checks are never paid from a workspace's budget.
function BudgetLine({ budget }) {
  return (
    <div className="text-xs text-gray-400" data-testid="quality-budget">
      <span className="font-semibold text-gray-300">Quality-check budget</span>
      <InfoTip label="About the quality-check budget">
        Real quality checks spend money on a model. They are paid from this separate budget, never from a workspace's
        budget. Each check is cut to the per-check limit and to what is left this month. Offline test runs cost nothing.
      </InfoTip>
      {' '}{q.budgetText(budget)}
    </div>
  )
}

function RunForm({ options, onStarted }) {
  const [form, setForm] = useState(() => q.defaultForm(options))
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState({ text: '', ok: true })
  const families = q.familyChoices(options)
  const fam = q.selectedFamily(form, options)
  const problem = q.formProblem(form, options)
  const set = patch => setForm(f => ({ ...f, ...patch }))

  const submit = async e => {
    e.preventDefault()
    if (problem || busy) return
    setBusy(true)
    setMsg({ text: '', ok: true })
    try {
      const r = await apiFetch('/api/quality-ab/runs', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(q.runPayload(form)),
      })
      const d = await readJson(r)
      if (r.ok) {
        setMsg({ text: d.is_test ? 'Offline test run started.' : 'Quality check started. It runs in the background.', ok: true })
        onStarted(d.run_id)
      } else setMsg({ text: d.error || 'The check could not start.', ok: false })
    } catch { setMsg({ text: 'The check could not start.', ok: false }) }
    setBusy(false)
  }

  return (
    <Collapsible title="Run a quality check" summary="send original and compressed prompts to the same model" defaultOpen={false} testid="quality-run-form">
      <form onSubmit={submit} className="space-y-3 text-xs text-gray-300">
        <div className="text-gray-500">
          Uses {options.golden_set ? `${options.golden_set.count} synthetic tasks (${options.golden_set.name})` : 'the golden task set'}.
          Synthetic means machine-made for testing, not your real prompts.
          <InfoTip label="About the task set">
            Each task has a mechanical check (an exact answer, fields in JSON, a number), so no model has to grade it.
            Real prompts can be added only from workspaces that opted in and store content.
          </InfoTip>
        </div>
        <fieldset className="flex flex-wrap items-center gap-4">
          <legend className="sr-only">Compression levels</legend>
          <span className="text-gray-400">Levels to test
            <InfoTip label="About levels">The original prompt is always sent as the baseline. Each level you tick is compared with it.</InfoTip>
          </span>
          {(options.levels || ['O1', 'O2']).map(l => (
            <label key={l} className="flex items-center gap-1">
              <input type="checkbox" checked={form.levels.includes(l)} onChange={() => set({ levels: q.toggleLevel(form.levels, l) })} />
              {q.LEVEL_TEXT[l] || l}
            </label>
          ))}
        </fieldset>
        <div className="flex flex-wrap items-center gap-4">
          <label className="flex items-center gap-2">Model
            <select value={form.family} onChange={e => set({ family: e.target.value, judge: false })}
              className="bg-cc-bg border border-cc-border rounded px-2 py-1" data-testid="quality-family">
              {families.map(f => (
                <option key={f.id} value={f.id} disabled={!f.available}>{f.label}{f.available ? '' : ' (not set up on the server)'}</option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2">Samples per task
            <input type="number" min="1" max={options.max_samples || 5} value={form.k} onChange={e => set({ k: e.target.value })}
              className="w-16 bg-cc-bg border border-cc-border rounded px-2 py-1" data-testid="quality-k" />
            <InfoTip label="About samples">Each task is asked this many times, so ordinary run-to-run noise is not mistaken for a compression effect.</InfoTip>
          </label>
          <label className="flex items-center gap-2">Spend cap (USD)
            <input type="number" min="0" step="0.5" value={form.spendCap} onChange={e => set({ spendCap: e.target.value })}
              disabled={form.family === 'stub'} className="w-20 bg-cc-bg border border-cc-border rounded px-2 py-1" data-testid="quality-cap" />
            <InfoTip label="About the spend cap">
              The check stops when this much is spent. It is cut to the per-check limit ({q.usd(options.limits && options.limits.run_cap_usd)})
              and to what is left of the month ({q.usd(options.limits && options.limits.month_cap_usd)} a month).
            </InfoTip>
          </label>
        </div>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={form.judge} disabled={!fam || !fam.judge_available} onChange={e => set({ judge: e.target.checked })}
            data-testid="quality-judge" />
          Also ask a second model to compare the answers (judge)
          <InfoTip label="About the judge">
            {options.judge_note || 'A second model compares the two answers without knowing which is compressed.'} It is an
            estimate, not a measurement. It needs the harness key on the server; without it this stays off.
          </InfoTip>
          {fam && !fam.judge_available && form.family !== 'stub' ? <span className="text-gray-500">(needs the harness key and the other Claude tier)</span> : null}
        </label>
        {problem ? <div className="text-yellow-400" data-testid="quality-problem">{problem}</div> : null}
        <div className="flex items-center gap-3">
          <button type="submit" disabled={!!problem || busy}
            className="px-3 py-1.5 rounded bg-cyan-600 text-white disabled:opacity-40 disabled:cursor-not-allowed" data-testid="quality-start">
            {busy ? 'Starting...' : form.family === 'stub' ? 'Run offline test' : 'Start quality check'}
          </button>
          {msg.text ? <span className={msg.ok ? 'text-green-400' : 'text-red-400'} data-testid="quality-msg">{msg.text}</span> : null}
        </div>
      </form>
    </Collapsible>
  )
}

function ReviewQueue({ runId, onLabelled }) {
  const [queue, setQueue] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let live = true
    setQueue(null)
    if (!runId) return undefined
    ;(async () => {
      try {
        const r = await apiFetch(q.queueUrl(runId))
        const d = r.ok ? await r.json() : { queue: [] }
        if (live) setQueue(d.queue || [])
      } catch { if (live) setError('Could not load the review queue.') }
    })()
    return () => { live = false }
  }, [runId])

  const label = async (item, value) => {
    setError('')
    try {
      const r = await apiFetch('/api/quality-ab/labels', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(q.labelPayload(item, value)),
      })
      if (r.ok) { setQueue(cur => q.withoutItem(cur || [], item.id)); onLabelled() } else setError((await readJson(r)).error || 'The label was not saved.')
    } catch { setError('The label was not saved.') }
  }

  const item = queue && queue[0]
  return (
    <Collapsible title="Review answers" summary={queue ? `${queue.length} waiting` : ''} defaultOpen={false} testid="quality-review">
      <div className="text-xs text-gray-500">
        Pick the better answer, or a tie.
        <InfoTip label="About blind review">
          Two answers to the same task, in an order that does not tell you which was compressed. Pick the better one, or a tie.
          Your labels show whether the judge's opinion can be trusted. The side order is shuffled and the level is hidden so
          you cannot be swayed by it. Mostly pairs where the judge and the exact check disagree are shown.
        </InfoTip>
      </div>
      {error ? <div className="text-xs text-red-400">{error}</div> : null}
      {!runId ? <div className="text-xs text-gray-500">Start a check with the judge on to get answers to review.</div> : null}
      {runId && queue && !item ? <div className="text-xs text-gray-500">Nothing to review for this run.</div> : null}
      {item ? (
        <div className="space-y-2" data-testid="quality-review-item">
          <div className="text-[11px] text-gray-500">Task kind: {item.kind}</div>
          <pre className="whitespace-pre-wrap text-[11px] text-gray-400 bg-black/20 rounded p-2 max-h-40 overflow-auto">{item.task}</pre>
          <div className="grid md:grid-cols-2 gap-2">
            <div><div className="text-xs font-semibold text-gray-300">Answer A</div>
              <pre className="whitespace-pre-wrap text-xs text-gray-200 bg-black/20 rounded p-2" data-testid="answer-a">{item.answer_a}</pre></div>
            <div><div className="text-xs font-semibold text-gray-300">Answer B</div>
              <pre className="whitespace-pre-wrap text-xs text-gray-200 bg-black/20 rounded p-2" data-testid="answer-b">{item.answer_b}</pre></div>
          </div>
          <div className="flex gap-2">
            {q.LABEL_CHOICES.map(c => (
              <button key={c.value} type="button" onClick={() => label(item, c.value)} data-testid={`label-${c.value}`}
                className="px-3 py-1.5 rounded border border-cc-border text-xs text-gray-200 hover:bg-white/10">{c.text}</button>
            ))}
          </div>
        </div>
      ) : null}
    </Collapsible>
  )
}

function Agreement({ agreement }) {
  if (!agreement || !(agreement.n > 0)) {
    return <div className="text-xs text-gray-500" data-testid="quality-agreement">Judge versus people: no labels yet. Label answers in "Review answers" to see how often the judge agrees.</div>
  }
  return (
    <div className="text-xs text-gray-400" data-testid="quality-agreement">
      Judge versus people: {Math.round(agreement.agreement * 100)}% agree on {agreement.n} labelled pairs. {q.AGREEMENT_TEXT[agreement.status]}
      <InfoTip label="About agreement">
        The judge may only be used for gating when it agrees with people at least 85% of the time on at least 30 labelled pairs.
      </InfoTip>
    </div>
  )
}

// Compression quality: original versus compressed prompt on the same model, scored by exact checks first.
export default function QualityHarness() {
  const [includeTest, setIncludeTest] = useState(false)
  const [runs, setRuns] = useState([])
  const [runId, setRunId] = useState('')
  const [report, setReport] = useState(null)
  const [agreement, setAgreement] = useState(null)
  const [options, setOptions] = useState(null)
  const [budget, setBudget] = useState(null)
  const [error, setError] = useState('')
  const [tick, setTick] = useState(0)
  const refresh = useCallback(() => setTick(t => t + 1), [])

  useEffect(() => {
    let live = true
    ;(async () => {
      try {
        const [o, b] = await Promise.all([apiFetch('/api/quality-ab/options'), apiFetch('/api/quality-ab/budget')])
        if (live && o.ok) setOptions(await o.json())
        if (live && b.ok) setBudget(await b.json())
      } catch { /* the form and budget line simply stay hidden */ }
    })()
    return () => { live = false }
  }, [tick])

  useEffect(() => {
    let live = true
    ;(async () => {
      try {
        const r = await apiFetch(q.runsUrl(includeTest))
        const d = r.ok ? await r.json() : { runs: [] }
        if (!live) return
        const list = d.runs || []
        setRuns(list)
        const pick = list.find(x => x.run_id === runId) || list[0]
        if (pick && pick.run_id !== runId) setRunId(pick.run_id)
        if (pick) {
          const rr = await apiFetch(`/api/quality-ab/runs/${pick.run_id}`)
          if (live && rr.ok) setReport(await rr.json())
        } else if (live) { setReport(null); setRunId('') }
        const ag = await apiFetch('/api/quality-ab/agreement')
        if (live && ag.ok) setAgreement(await ag.json())
      } catch (e) { if (live) setError('Could not load quality results.') }
    })()
    return () => { live = false }
  }, [includeTest, runId, tick])

  const levels = report?.summary?.levels || []
  return (
    <div className="bg-cc-surface rounded-xl border border-cc-border p-4 space-y-3" data-testid="quality-harness">
      <div className="flex items-center gap-3">
        <h3 className="text-sm font-semibold text-gray-300">Does compression change answer quality?</h3>
        <label className="text-xs text-gray-500 flex items-center gap-1 ml-auto">
          <input type="checkbox" checked={includeTest} onChange={e => setIncludeTest(e.target.checked)} />
          Show offline test runs
        </label>
      </div>
      <BudgetLine budget={budget} />
      {options ? <RunForm options={options} onStarted={id => { setIncludeTest(true); setRunId(id); refresh() }} /> : null}
      {error && <div className="text-xs text-red-400">{error}</div>}
      {runs.length > 1 && (
        <label className="text-xs text-gray-500 flex items-center gap-2">Run
          <select value={runId} onChange={e => setRunId(e.target.value)} className="bg-cc-bg border border-cc-border rounded px-2 py-1 text-gray-300">
            {runs.map(r => <option key={r.run_id} value={r.run_id}>{r.model} ({r.status}{r.is_test ? ', test' : ''}) {r.run_id}</option>)}
          </select>
        </label>
      )}
      {!report && !error && (
        <div className="text-xs text-gray-500">
          No quality runs yet{runs.length === 0 && !includeTest ? ' (offline test runs are hidden)' : ''}. A run sends the
          original and the compressed prompt to the same model and compares the answers.
        </div>
      )}
      {report && (
        <>
          {report.run.is_test && <div className="text-xs text-yellow-400">{q.TEST_RUN_NOTE}</div>}
          <div className="text-xs text-gray-500">
            Model {report.run.model} | {report.run.k} samples each | tolerance {report.summary.tolerance_points} points |
            spent ${report.run.spend_usd.toFixed(4)} of ${report.run.spend_cap_usd} | {report.run.status}
          </div>
          <table className="w-full text-left">
            <thead><tr className="text-xs text-gray-500">
              <th className="px-3 py-1">Level</th><th className="px-3 py-1">Tasks</th>
              <th className="px-3 py-1">Quality change</th><th className="px-3 py-1">95% range</th>
              <th className="px-3 py-1">Saving</th><th className="px-3 py-1">Verdict</th>
            </tr></thead>
            <tbody>{levels.map(l => <LevelRow key={l.level} l={l} />)}</tbody>
          </table>
          {report.judge_note && <div className="text-xs text-gray-500">{report.judge_note}.</div>}
          {report.cbe_correlation && (
            <div className="text-xs text-gray-400">
              {q.CORRELATION_TEXT[report.cbe_correlation.label]}
              {report.cbe_correlation.r != null ? ` (correlation ${report.cbe_correlation.r}, ${report.cbe_correlation.n} pairs)` : ''}
            </div>
          )}
        </>
      )}
      <ReviewQueue runId={runId} onLabelled={refresh} />
      <Agreement agreement={agreement} />
    </div>
  )
}
