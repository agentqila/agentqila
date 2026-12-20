import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import * as v from '../ds/evalView'
import * as g from '../ds/evalGate'
import { apiFetch } from '../api'
import Collapsible from './ds/Collapsible'
import { Note, postJson, readJson, useEvalGet } from './evalUi'
import GateResult, { GateActions } from './EvalGate'

const SELECT = 'px-2 py-1 rounded bg-black/30 border border-cc-border text-xs text-gray-200 max-w-[22rem]'

async function putJson(path, body) {
  try {
    const r = await apiFetch(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    return { ok: r.ok, status: r.status, data: await readJson(r) }
  } catch {
    return { ok: false, status: 0, data: {} }
  }
}

async function saveDownload(format, body, filename) {
  const r = await apiFetch(g.gateUrl(format), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  if (!r.ok) return false
  const url = URL.createObjectURL(await r.blob())
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
  return true
}

// Compare a candidate eval run with the baseline and gate it: did a prompt, model, agent or config change help or hurt on
// your golden set, and is the difference more than chance? The baseline defaults to the one pinned for the dataset. The
// verdicts are the ones `agentqila eval gate` gives CI. Mount: Quality > Compare setups, under the A/B tests.
export default function EvalCompare() {
  const runs = useEvalGet('/api/eval/runs')
  const list = (runs.data && runs.data.runs) || []
  const [params] = useSearchParams()  // a shared link: ?dataset=D&candidate=RUN (&item=ID marks one regressed item)
  const [dataset, setDataset] = useState(params.get('dataset') || '')
  const [baseline, setBaseline] = useState(g.PINNED)
  const [cand, setCand] = useState(params.get('candidate') || '')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const names = g.datasetNames(list)
  const ds = dataset || (names.length === 1 ? names[0] : '')
  const mine = g.runsOf(list, ds)
  const pinned = useEvalGet(ds ? g.baselineUrl(ds) : null)
  const pin = pinned.data && pinned.status === 200 ? pinned.data.baseline : null
  const body = ds && cand ? g.gateBody({ dataset: ds, baseline, candidate: cand }) : null
  const [state, setState] = useState({ key: '', res: null, status: 0, error: '' })
  const key = body ? JSON.stringify(body) : ''
  const pinId = pin ? pin.run_id : ''
  useEffect(() => {
    if (!body || (baseline === g.PINNED && pinned.loading)) return undefined
    let live = true
    postJson(g.gateUrl('json'), body).then(r => { if (live) setState({ key, res: r.ok ? r.data : null, status: r.status, error: r.ok ? '' : (r.data.error || 'The gate could not be computed.') }) })
    return () => { live = false }
  }, [key, pinId, pinned.loading]) // eslint-disable-line react-hooks/exhaustive-deps
  const res = state.key === key && state.res ? state.res : null

  const doPin = async () => {
    setBusy(true)
    const r = await putJson('/api/eval/baseline', g.pinBody({ dataset: ds, runId: cand }))
    setBusy(false)
    if (r.ok) { setMessage(`Run ${cand.slice(0, 8)} is now the pinned baseline.`); pinned.reload() } else setMessage(g.pinError(r.status))
  }
  const download = async format => {
    setBusy(true)
    const name = g.DOWNLOADS.find(d => d[0] === format)[2]
    const ok = await saveDownload(format, body, name).catch(() => false)
    setBusy(false)
    setMessage(ok ? `Saved ${name}.` : 'The report could not be downloaded.')
  }

  return (
    <Collapsible title="Compare two eval runs" summary="did a prompt, model, agent or config change help or hurt on your golden set, and is it more than chance?" testid="eval-compare" anchor="eval-compare" defaultOpen={false}>
      {runs.error && <Note>{runs.error}</Note>}
      {!runs.loading && list.length === 0 && <Note>No eval runs yet. Run `agentqila eval run`, then pin a baseline and gate changes with `agentqila eval gate`.</Note>}
      {list.length > 0 && (
        <div className="flex flex-wrap gap-3 text-xs text-gray-300" data-testid="gate-controls">
          <label className="flex items-center gap-2">Dataset
            <select aria-label="Dataset" value={ds} onChange={e => { setDataset(e.target.value); setCand(''); setBaseline(g.PINNED); setMessage('') }} className={SELECT}>
              <option value="">choose a dataset</option>
              {names.map(n => <option key={n} value={n}>{n}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-2">Baseline
            <select aria-label="Baseline" value={baseline} onChange={e => setBaseline(e.target.value)} className={SELECT} disabled={!ds}>
              <option value={g.PINNED}>{pin ? `Pinned baseline (${pin.target_label || String(pin.run_id).slice(0, 8)})` : 'Pinned baseline (none yet)'}</option>
              {mine.map(r => <option key={r.run_id} value={r.run_id}>{g.runLabelText(r)}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-2">Candidate
            <select aria-label="Candidate" value={cand} onChange={e => { setCand(e.target.value); setMessage('') }} className={SELECT} disabled={!ds}>
              <option value="">choose a run</option>
              {mine.map(r => <option key={r.run_id} value={r.run_id}>{g.runLabelText(r)}</option>)}
            </select>
          </label>
        </div>
      )}
      {ds && <Note testid="gate-pin-line">{g.pinLine(pin)}</Note>}
      {state.key === key && state.status === 422 && <Note testid="eval-compare-refused">{state.error}</Note>}
      {state.key === key && state.status === 404 && <Note>One of those runs was not found in this workspace.</Note>}
      {res && (
        <div className="space-y-3" data-testid="eval-compare-result">
          <Note>{v.runLabel({ judge_model: res.candidate.judge_model })}</Note>
          <GateResult res={res} runHref={g.itemHref} currentItem={params.get('item') || ''} />
          <GateActions pinReason={g.pinBlock({ candidate: cand, runs: list, pin, dataset: ds })} onPin={doPin} onDownload={download} busy={busy} message={message} />
        </div>
      )}
      {!res && body && state.key !== key && <Note>Computing the gate...</Note>}
    </Collapsible>
  )
}
