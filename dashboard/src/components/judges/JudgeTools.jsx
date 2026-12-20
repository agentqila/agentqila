import React, { useEffect, useState } from 'react'
import { jget, jsend } from './judgesApi'
import { BTN, BTN_MAIN, BTN_MONEY, ErrorList, Field, INPUT, ItemsEditor, Pill, Select, Td, Th } from './JudgesShared'
import { errorLines, fmtUsd } from './judgesLogic'
import {
  STAGE_TONE, changeLine, dryRunLines, forecastLines, historyLine, pct, qualityLines, scriptedBody, setItemsBody, stageActions, trendBars,
} from './judgesConfigLogic'

// Governance and quality tools of one judge, shown in its drawer: review stages with history, diff and rollback; a dry run that
// never calls a model; a cost forecast; saved test sets; the pass-rate trend and failures; export. Rust decides every answer.

const base = (id) => `/api/judges/${encodeURIComponent(id)}`
const q = (v, fallback) => (v == null ? fallback : v)

/** Stage controls, the version history with who did what, a diff against the version before, and rollback. */
export function JudgeGovernance({ judge, versions, you, onChanged, send = jsend }) {
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const [hist, setHist] = useState(null)
  const [open, setOpen] = useState(0)
  useEffect(() => {
    let live = true
    jget(`${base(judge.judge_id)}/history`).then((d) => { if (live) setHist(d.history || []) }).catch(() => { if (live) setHist([]) })
    return () => { live = false }
  }, [judge.judge_id, versions.map((v) => `${v.version}${v.stage}`).join(',')]) // eslint-disable-line react-hooks/exhaustive-deps
  const act = async (v, a) => {
    setBusy(true); setErrs([])
    const r = await send('POST', `${base(judge.judge_id)}/versions/${v.version}/${a.path}`, {})
    setBusy(false)
    if (r.ok) onChanged(); else setErrs(errorLines(r.data))
  }
  const system = judge.scope_kind === 'system'
  return (
    <section className="space-y-2" data-testid="judge-governance">
      <h4 className="text-xs font-semibold text-gray-200">Review, history and rollback</h4>
      <ErrorList lines={errs} testid="judge-governance-errors" />
      <table className="w-full" data-testid="judge-history">
        <thead><tr><Th>Version</Th><Th>Stage</Th><Th>Who</Th><Th><span className="sr-only">Actions</span></Th></tr></thead>
        <tbody>{(hist || versions).map((v) => {
          const acts = stageActions(v, { ...you, system })
          return (
            <React.Fragment key={v.version}>
              <tr className="border-t border-cc-border" data-testid="judge-history-row">
                <Td>v{v.version}{judge.active_version === v.version ? ' (pinned)' : ''}</Td>
                <Td><Pill tone={STAGE_TONE[v.stage] || 'text-gray-300'}>{String(v.stage || v.state).replace(/_/g, ' ')}</Pill></Td>
                <Td title={v.body_hash}>{historyLine(v).split(' · ').slice(2).join(' · ')}</Td>
                <Td>
                  <span className="inline-flex flex-wrap gap-1">
                    {acts.map((a) => <button key={a.id} type="button" className={BTN} disabled={busy || !!a.blocked} title={a.blocked || undefined} onClick={() => act(v, a)} data-testid={`judge-stage-${a.id}`}>{a.label}</button>)}
                    {v.changes && v.changes.length ? <button type="button" className={BTN} onClick={() => setOpen(open === v.version ? 0 : v.version)} data-testid="judge-diff-toggle">{open === v.version ? 'Hide changes' : `Changes (${v.changes.length})`}</button> : null}
                  </span>
                </Td>
              </tr>
              {open === v.version ? <tr><td colSpan={4} className="px-3 pb-2"><ul className="text-xs text-gray-300 font-mono list-disc pl-4" data-testid="judge-diff">{v.changes.map((c, i) => <li key={i}>{changeLine(c)}</li>)}</ul></td></tr> : null}
            </React.Fragment>
          )
        })}</tbody>
      </table>
      <p className="cc-text-meta text-gray-500">The person who wrote a version cannot approve it. Rolling back re-activates an approved version and moves the rules that ran the one it replaces.</p>
    </section>
  )
}

/** A dry run: one pasted sample, a scripted reply, no model call, no spend. Shows what would be sent and what Rust would decide. */
export function JudgeDryRun({ judge, version, kind, send = jsend }) {
  const [item, setItem] = useState({ input: '', response: '', context: '' })
  const [reply, setReply] = useState(kind === 'webhook' ? 'pass' : '4')
  const [out, setOut] = useState(null)
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const run = async () => {
    setBusy(true); setErrs([]); setOut(null)
    const body = { item: { input: item.input, response: item.response, context: item.context.trim() ? [item.context] : [] }, scripted: scriptedBody(kind, reply) }
    const r = await send('POST', `${base(judge.judge_id)}/versions/${version}/dry-run`, body)
    setBusy(false)
    if (r.ok) setOut(r.data.result); else setErrs(errorLines(r.data))
  }
  const replyRows = kind === 'webhook' ? [{ value: 'pass', label: 'passes' }, { value: 'fail', label: 'fails' }] : [1, 2, 3, 4, 5].map((n) => ({ value: String(n), label: `scores ${n}` }))
  return (
    <section className="space-y-2" data-testid="judge-dry-run">
      <h4 className="text-xs font-semibold text-gray-200">Dry run (no model call, no cost)</h4>
      <ItemsEditor items={[item]} onChange={(l) => setItem(l[0] || item)} />
      {kind === 'deterministic' ? <p className="cc-text-meta text-gray-500">This check runs for real on the sample (it is local).</p>
        : <Field label="Pretend the judge" htmlFor="dry-reply"><Select id="dry-reply" value={reply} rows={replyRows} onChange={setReply} /></Field>}
      <button type="button" className={BTN_MAIN} disabled={busy || !item.response.trim()} onClick={run} data-testid="judge-dry-run-go">Dry run</button>
      <ErrorList lines={errs} testid="judge-dry-run-errors" />
      {out ? (
        <div className="space-y-1" data-testid="judge-dry-run-result">
          {dryRunLines(out).map((l, i) => <p key={i} className="text-xs text-gray-300">{l}</p>)}
          {out.rendered_prompt ? <details><summary className="cursor-pointer text-xs text-gray-400">What the judge model would receive</summary><pre className="text-xs text-gray-300 whitespace-pre-wrap">{out.rendered_prompt}</pre></details> : null}
          {out.reason_code ? <p className="cc-text-meta text-gray-500">Check result: {String(out.reason_code).replace(/_/g, ' ')}</p> : null}
        </div>
      ) : null}
    </section>
  )
}

/** Cost forecast before enabling: sample percent x runs a day x price. A read; nothing is called. */
export function JudgeForecast({ judge, version }) {
  const [pctIn, setPctIn] = useState('5')
  const [runs, setRuns] = useState('')
  const [res, setRes] = useState(null)
  const [err, setErr] = useState('')
  const go = () => {
    setErr('')
    jget(`${base(judge.judge_id)}/versions/${version}/forecast?sample_pct=${encodeURIComponent(pctIn || 0)}&runs_per_day=${encodeURIComponent(runs === '' ? -1 : runs)}`)
      .then(setRes).catch((e) => setErr(String((e && e.message) || 'The forecast failed.')))
  }
  return (
    <section className="space-y-2" data-testid="judge-forecast">
      <h4 className="text-xs font-semibold text-gray-200">Cost forecast</h4>
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Sample, percent of runs" htmlFor="fc-pct"><input id="fc-pct" type="number" min="0" max="100" className={`${INPUT} w-24`} value={pctIn} onChange={(e) => setPctIn(e.target.value)} /></Field>
        <Field label="Runs a day" htmlFor="fc-runs" hint="Empty: this workspace's last 7 days."><input id="fc-runs" type="number" min="0" className={`${INPUT} w-24`} value={runs} onChange={(e) => setRuns(e.target.value)} /></Field>
        <button type="button" className={BTN} onClick={go} data-testid="judge-forecast-go">Forecast</button>
      </div>
      {err ? <p className="text-xs text-red-300">{err}</p> : null}
      {forecastLines(res).map((l, i) => <p key={i} className="text-xs text-gray-300" data-testid="judge-forecast-line">{l}</p>)}
    </section>
  )
}

/** Saved test sets (scrubbed example text; needs content storage on) and the live test of one. The live test is capped. */
export function JudgeTestSets({ judge, version, canWrite, canAuthor, schema, send = jsend }) {
  const [sets, setSets] = useState([])
  const [items, setItems] = useState([{ input: '', response: '', context: '', label: '' }])
  const [name, setName] = useState('')
  const [errs, setErrs] = useState([])
  const [out, setOut] = useState(null)
  const [busy, setBusy] = useState(false)
  const reload = () => jget(`/api/judge-test-sets?judge=${encodeURIComponent(judge.judge_id)}`).then((d) => setSets(d.sets || [])).catch(() => setSets([]))
  useEffect(() => { reload() }, [judge.judge_id]) // eslint-disable-line react-hooks/exhaustive-deps
  const save = async () => {
    setBusy(true); setErrs([])
    const r = await send('POST', '/api/judge-test-sets', { judge_id: judge.judge_id, name, items: setItemsBody(items) })
    setBusy(false)
    if (r.ok) { setName(''); reload() } else setErrs(errorLines(r.data))
  }
  const del = async (id) => { const r = await send('DELETE', `/api/judge-test-sets/${encodeURIComponent(id)}`); if (r.ok) reload(); else setErrs(errorLines(r.data)) }
  const live = async (id) => {
    setBusy(true); setErrs([]); setOut(null)
    const r = await send('POST', `${base(judge.judge_id)}/versions/${version}/test`, { set_id: id })
    setBusy(false)
    if (r.ok) setOut(r.data); else setErrs(errorLines(r.data))
  }
  const labelRows = [{ value: '', label: 'no label' }, { value: 'pass', label: 'should pass' }, { value: 'fail', label: 'should fail' }]
  return (
    <section className="space-y-2" data-testid="judge-test-sets">
      <h4 className="text-xs font-semibold text-gray-200">Test sets and calibration</h4>
      <p className="cc-text-meta text-gray-500">Label examples as should pass or should fail and the live test reports agreement, precision, recall and kappa. Saved text has secrets and PII removed.</p>
      {sets.length ? (
        <ul className="text-xs text-gray-300 space-y-1">{sets.map((s) => (
          <li key={s.set_id} className="flex flex-wrap items-center gap-2" data-testid="judge-test-set">
            <span className="font-mono">{s.name}</span><Pill>{s.items} items</Pill>
            {canWrite ? <button type="button" className={BTN_MONEY} disabled={busy || (schema && schema.kill_switch)} onClick={() => live(s.set_id)} data-testid="judge-test-set-run">Run live (calls the judge model, capped)</button> : null}
            {canAuthor ? <button type="button" className={BTN} onClick={() => del(s.set_id)}>Delete</button> : null}
          </li>))}</ul>
      ) : <p className="text-xs text-gray-500">No saved test sets.</p>}
      {canAuthor ? (
        <div className="space-y-2">
          <ItemsEditor items={items} onChange={setItems} />
          {items.map((it, i) => <Select key={i} id={`set-label-${i}`} value={it.label || ''} rows={labelRows} onChange={(v) => setItems(items.map((x, n) => (n === i ? { ...x, label: v } : x)))} />)}
          <div className="flex flex-wrap gap-2 items-end">
            <Field label="Set name" htmlFor="set-name"><input id="set-name" className={`${INPUT} w-56`} value={name} onChange={(e) => setName(e.target.value)} /></Field>
            <button type="button" className={BTN_MAIN} disabled={busy || !name.trim() || !setItemsBody(items).length} onClick={save} data-testid="judge-test-set-save">Save set</button>
          </div>
        </div>
      ) : null}
      <ErrorList lines={errs} testid="judge-test-sets-errors" />
      {out ? (
        <div data-testid="judge-test-set-result">
          <p className="text-xs text-gray-300">Cost of this test: {fmtUsd(out.cost_usd)}</p>
          {qualityLines(out.quality).map((l, i) => <p key={i} className="text-xs text-gray-300">{l}</p>)}
        </div>
      ) : null}
    </section>
  )
}

/** Pass-rate trend, breach, drift, the failures list with run links, and downloads. */
export function JudgeReport({ judge }) {
  const [rep, setRep] = useState(null)
  const [fails, setFails] = useState([])
  useEffect(() => {
    let live = true
    jget(`${base(judge.judge_id)}/report?days=30`).then((d) => { if (live) setRep(d) }).catch(() => {})
    jget(`${base(judge.judge_id)}/report?what=failures`).then((d) => { if (live) setFails(d.failures || []) }).catch(() => {})
    return () => { live = false }
  }, [judge.judge_id])
  const bars = trendBars(rep && rep.trend)
  return (
    <section className="space-y-2" data-testid="judge-report">
      <h4 className="text-xs font-semibold text-gray-200">Results</h4>
      {rep ? <p className="text-xs text-gray-300">Last 30 days: {q(rep.stats.n, 0)} scored, pass rate {pct(rep.stats.pass_rate)}.{rep.breach && rep.breach.breach ? ' Below the minimum you set.' : ''}</p> : null}
      {rep && rep.drift && rep.drift.length ? <p className="text-xs text-amber-300" data-testid="judge-drift">Drift: {rep.drift.map((a) => String(a.kind).replace(/_/g, ' ')).join(', ')}.</p> : null}
      {bars.length ? (
        <ul className="space-y-0.5" data-testid="judge-trend">{bars.map((r) => (
          <li key={r.day} className="flex items-center gap-2 text-xs text-gray-400"><span className="font-mono w-24">{r.day}</span>
            <span className="h-2 bg-cyan-500/60 rounded" style={{ width: `${r.width}%`, minWidth: 2, maxWidth: '12rem' }} aria-hidden="true" /><span>{pct(r.pass_rate)} of {r.scored}</span></li>))}</ul>
      ) : <p className="text-xs text-gray-500">No scored runs yet.</p>}
      {fails.length ? (
        <table className="w-full" data-testid="judge-failures"><thead><tr><Th>Run</Th><Th>Version</Th><Th>Score</Th><Th>When</Th></tr></thead>
          <tbody>{fails.slice(0, 20).map((f) => (
            <tr key={`${f.run_id}-${f.execution_id}`} className="border-t border-cc-border"><Td><a className="text-cyan-300 hover:underline font-mono" href={`/runs/${encodeURIComponent(f.run_id || f.item_id)}`}>{String(f.run_id || f.item_id).slice(0, 12)}</a></Td><Td>v{f.judge_version}</Td><Td>{f.score == null ? '' : Number(f.score).toFixed(2)}</Td><Td>{String(f.created_at || '').slice(0, 16)}</Td></tr>))}</tbody></table>
      ) : null}
      <p className="text-xs"><a className="text-cyan-300 hover:underline" href={`${base(judge.judge_id)}/report?format=csv`}>Trend (CSV)</a> · <a className="text-cyan-300 hover:underline" href={`${base(judge.judge_id)}/report?what=failures&format=csv`}>Failures (CSV)</a> · <a className="text-cyan-300 hover:underline" href={`${base(judge.judge_id)}/export`} download={`${judge.slug}.json`}>Definition (JSON)</a></p>
    </section>
  )
}
