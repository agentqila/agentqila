import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from '../store'
import Alert from './ds/Alert'
import InfoTip from './ds/InfoTip'
import { Pill, Seg, useIsAdmin } from './ds/Wf'
import * as r from '../ds/evalReview'
import EvalReviewAgreement from './EvalReviewAgreement'
import { Note, postJson, useEvalGet } from './evalUi'

// Quality > Review: the annotation queue. Three queues (approve goldens, label outputs, disagreements) and the judge
// agreement view, in the look of the Users and Explorer consoles: a list on the left, the open item on the right, a
// progress bar on top. The judge's answer is hidden while a person labels, and shown only after the label is saved.
// Who may see and do what is decided by the server (content, write and config permissions); this file only asks.

const BTN = 'px-3 py-1.5 rounded border text-xs font-mono'
const OK_BTN = `${BTN} border-emerald-500/60 text-emerald-200 hover:bg-emerald-500/10`
const BAD_BTN = `${BTN} border-red-500/60 text-red-200 hover:bg-red-500/10`
const PLAIN_BTN = `${BTN} border-white/15 text-gray-300 hover:text-white`

export function ProgressBar({ p }) {
  const v = r.progress(p)
  return (
    <div className="flex items-center gap-3" data-testid="review-progress">
      <div role="progressbar" aria-valuemin={0} aria-valuemax={v.total} aria-valuenow={v.done} aria-label="Review progress" className="h-2 w-40 rounded bg-white/10 overflow-hidden">
        <div className="h-full bg-cyan-400" style={{ width: `${v.pct}%` }} />
      </div>
      <span className="cc-text-label font-mono text-gray-400">{v.text}</span>
    </div>
  )
}

function Block({ label, children }) {
  return children ? (
    <div className="space-y-0.5">
      <div className="cc-text-label font-mono uppercase text-gray-500">{label}</div>
      <div className="text-xs text-gray-200 whitespace-pre-wrap break-words rounded bg-black/30 border border-white/10 px-2 py-1.5 max-h-48 overflow-y-auto">{children}</div>
    </div>
  ) : null
}

function Skip({ onSkip, disabled }) {
  const [open, setOpen] = useState(false)
  const [why, setWhy] = useState('')
  if (!open) return <button type="button" className={PLAIN_BTN} onClick={() => setOpen(true)} disabled={disabled} data-testid="review-skip">Skip (s)</button>
  return (
    <span className="inline-flex items-center gap-1">
      <input aria-label="Reason to skip" value={why} onChange={e => setWhy(e.target.value)} placeholder="why skip?" maxLength={200}
        className="px-2 py-1 rounded bg-black/30 border border-white/15 text-xs" />
      <button type="button" className={PLAIN_BTN} disabled={!why.trim()} onClick={() => { onSkip(why.trim()); setOpen(false); setWhy('') }}>Skip</button>
    </span>
  )
}

function Assign({ target, mode, reviewers, onDone }) {
  const [who, setWho] = useState('')
  const [msg, setMsg] = useState('')
  return (
    <span className="inline-flex items-center gap-1 cc-text-label font-mono text-gray-400">
      <label>Assign to
        <select aria-label="Assign to a reviewer" value={who} onChange={e => setWho(e.target.value)} className="ml-1 px-1 py-1 rounded bg-black/30 border border-white/15">
          <option value="">unassigned</option>
          {reviewers.map(u => <option key={u.username} value={u.username}>{u.username}</option>)}
        </select>
      </label>
      <button type="button" className={PLAIN_BTN} onClick={async () => {
        const res = await postJson('/api/eval/review/assign', { mode, target, assignee: who })
        setMsg(res.ok ? (who ? `Reserved for ${who}` : 'Assignment cleared') : r.refusalText(res.data))
        if (res.ok) onDone()
      }}>Set</button>
      {msg ? <span role="status">{msg}</span> : null}
    </span>
  )
}

export function GoldenPane({ item, reviewers, admin, onDecide, onSkip, onAssign }) {
  const [why, setWhy] = useState('')
  useEffect(() => setWhy(''), [item && item.item_id])
  if (!item) return <Note>Nothing left to approve in this queue.</Note>
  const facts = r.goldenFacts(item)
  return (
    <div className="space-y-3" data-testid="review-golden">
      <div className="flex items-center gap-2 flex-wrap">
        <Pill tone={item.tier === 'content' ? 'warn' : 'plain'}>{item.tier || 'draft'} tier</Pill>
        <span className="cc-text-label font-mono text-gray-500">{item.dataset} · {item.item_id}</span>
      </div>
      <p className="cc-text-label font-mono text-gray-500">{r.provenanceLine(item)}</p>
      {item.input ? <Block label="Request">{item.input}</Block> : (
        <p className="text-xs text-gray-400" data-testid="review-no-text">No prompt or answer text is kept for this draft{item.tier === 'metadata' ? ': it was built from recorded structure only' : ''}. Judge it by the facts below.</p>
      )}
      <ul className="text-xs text-gray-200 space-y-0.5 list-disc pl-5">{facts.map(f => <li key={f}>{f}</li>)}</ul>
      {item.metadata && item.metadata.expected_behaviour ? <p className="text-xs text-gray-300">{item.metadata.expected_behaviour}</p> : null}
      <div className="flex items-center gap-2 flex-wrap">
        <input aria-label="Reason (optional)" value={why} onChange={e => setWhy(e.target.value)} placeholder="reason (optional)" maxLength={200}
          className="px-2 py-1 rounded bg-black/30 border border-white/15 text-xs w-56" />
        <button type="button" className={OK_BTN} onClick={() => onDecide('approved', why)} data-testid="review-approve">Approve (a)</button>
        <button type="button" className={BAD_BTN} onClick={() => onDecide('rejected', why)} data-testid="review-reject">Reject (x)</button>
        <Skip onSkip={onSkip} />
      </div>
      {admin ? <Assign target={`${item.dataset}|${item.item_id}`} mode="golden" reviewers={reviewers} onDone={onAssign} /> : null}
    </div>
  )
}

export function Reveal({ shown, kind, onNext }) {
  const j = shown.judge || {}
  const same = shown.agrees
  return (
    <div className={`rounded border px-3 py-2 space-y-1 text-xs ${same ? 'border-emerald-500/40 bg-emerald-500/[0.06]' : 'border-amber-500/40 bg-amber-500/[0.06]'}`} data-testid="review-reveal" role="status">
      <div className="text-gray-100"><strong>{same ? 'The judge agrees.' : 'The judge differs.'}</strong> You said {r.labelText(kind, shown.human)}; the judge said {r.labelText(kind, j.label)}{typeof j.score === 'number' ? ` (score ${j.score.toFixed(2)})` : ''} by {j.model}.</div>
      {j.reason ? <div className="text-gray-300">Judge's reason: {j.reason}</div> : null}
      <button type="button" className={PLAIN_BTN} onClick={onNext} data-testid="review-next">Next (j)</button>
    </div>
  )
}

export function LabelPane({ item, reviewers, admin, onSubmit, onSkip, onAssign, shown, onNext, bridge }) {
  const [why, setWhy] = useState('')
  const [err, setErr] = useState('')
  const whyRef = useRef(null)
  useEffect(() => { setWhy(''); setErr('') }, [item && item.target])
  if (!item) return <Note>Nothing left to label in this run.</Note>
  const scale = item.kind === 'ordinal' ? [1, 2, 3, 4, 5] : null
  const submit = async value => {
    if (!why.trim()) { setErr(r.REFUSALS.reason_required); if (whyRef.current) whyRef.current.focus(); return }
    setErr('')
    const res = await onSubmit(value, why)
    if (res && res.error) setErr(r.refusalText(res))
  }
  if (bridge) bridge.current = { submit }  // the keys p / f / 1-5 of the page press the same buttons
  return (
    <div className="space-y-3" data-testid="review-label">
      <div className="flex items-center gap-2 flex-wrap">
        <Pill>{item.metric}</Pill><span className="cc-text-label font-mono text-gray-500">{item.dataset} · {item.item_id} · rubric v{item.rubric_version}</span>
        <span className="cc-text-label font-mono text-gray-500">judge score hidden <InfoTip label="About hidden scores">The judge's score is hidden so it cannot anchor you. It is shown after you save your label.</InfoTip></span>
      </div>
      <Block label="Question">{item.input}</Block>
      <Block label="Reference answer">{item.expected_output}</Block>
      <Block label="Answer under test">{item.output}</Block>
      {shown ? <Reveal shown={shown} kind={item.kind} onNext={onNext} /> : (
        <>
          <input ref={whyRef} aria-label="Reason (one line, required)" value={why} onChange={e => setWhy(e.target.value)} placeholder="one-line reason (required)" maxLength={200}
            className="w-full px-2 py-1.5 rounded bg-black/30 border border-white/15 text-xs" />
          <div className="flex items-center gap-2 flex-wrap">
            {scale ? scale.map(n => <button key={n} type="button" className={PLAIN_BTN} onClick={() => submit(n)}>{n}</button>) : (
              <>
                <button type="button" className={OK_BTN} onClick={() => submit(1)} data-testid="review-pass">Pass (p)</button>
                <button type="button" className={BAD_BTN} onClick={() => submit(0)} data-testid="review-fail">Fail (f)</button>
              </>
            )}
            <Skip onSkip={onSkip} />
          </div>
          {err ? <p className="cc-text-label font-mono text-red-300" role="alert">{err}</p> : null}
        </>
      )}
      {admin ? <Assign target={item.target} mode="label" reviewers={reviewers} onDone={onAssign} /> : null}
    </div>
  )
}

export function DisagreementPane({ item }) {
  if (!item) return <Note>No human label differs from the judge yet.</Note>
  const d = item.detail || {}
  const kind = item.kind
  return (
    <div className="space-y-3" data-testid="review-disagreement">
      <div className="flex items-center gap-2 flex-wrap"><Pill tone="warn">gap {item.gap}</Pill><Pill>{item.metric}</Pill>
        <span className="cc-text-label font-mono text-gray-500">{item.run_id.slice(0, 8)} · {item.item_id} · {item.judge_model} v{item.rubric_version}</span></div>
      <Block label="Question">{d.input}</Block>
      <Block label="Reference answer">{d.expected_output}</Block>
      <Block label="Answer under test">{d.output}</Block>
      <div className="grid sm:grid-cols-2 gap-3 text-xs">
        <div className="rounded border border-white/10 p-2 space-y-1"><div className="text-gray-500 font-mono cc-text-label uppercase">{item.labeller}</div>
          <div className="text-gray-100">{r.labelText(kind, item.human_label)}</div><div className="text-gray-300">{item.reason || 'no reason recorded'}</div></div>
        <div className="rounded border border-white/10 p-2 space-y-1"><div className="text-gray-500 font-mono cc-text-label uppercase">judge {item.judge_model}</div>
          <div className="text-gray-100">{r.labelText(kind, item.judge_label)}{d.judge && typeof d.judge.score === 'number' ? ` (score ${d.judge.score.toFixed(2)})` : ''}</div>
          <div className="text-gray-300">{d.judge && d.judge.reason ? d.judge.reason : 'no reason stored'}</div></div>
      </div>
    </div>
  )
}

export function QueueList({ rows, selected, onPick, empty }) {
  if (!rows.length) return <Note testid="review-empty">{empty}</Note>
  return (
    <ul className="space-y-1 list-none p-0 m-0" data-testid="review-list" aria-label="Items to review">
      {rows.map((x, i) => (
        <li key={x.key}>
          <button type="button" onClick={() => onPick(i)} aria-current={i === selected ? 'true' : undefined}
            className={`w-full text-left px-2 py-1.5 rounded border text-xs ${i === selected ? 'border-cyan-400/60 bg-cyan-500/10 text-white' : 'border-white/10 text-gray-300 hover:border-white/30'}`}>
            <span className="block truncate">{x.title}</span><span className="block cc-text-label font-mono text-gray-500 truncate">{x.sub}</span>
          </button>
        </li>
      ))}
    </ul>
  )
}

const claim = (mode, target, extra = {}) => postJson('/api/eval/review/claim', { mode, target, ...extra })

export default function EvalReview({ initialMode = 'golden', initialRun = '' }) {
  const [mode, setMode] = useState(initialMode)
  const [run, setRun] = useState(initialRun)
  const [dataset, setDataset] = useState('')
  const [idx, setIdx] = useState(0)
  const [shown, setShown] = useState(null)
  const [note, setNote] = useState('')
  const bridge = useRef(null)
  const admin = useIsAdmin()
  const me = useStore(s => s.user?.username)
  const q = useEvalGet(mode === 'agreement' ? null : `/api/eval/review/queue?mode=${mode}${mode === 'label' && run ? `&run_id=${encodeURIComponent(run)}` : ''}${mode === 'golden' && dataset ? `&dataset=${encodeURIComponent(dataset)}` : ''}`)
  const people = useEvalGet(admin ? '/api/eval/review/reviewers' : null)
  const data = q.data && q.data.mode === mode ? q.data : {}  // the answer of another mode, still on screen for one render, is not this mode's
  const reviewers = (people.data && people.data.reviewers) || []
  const rows = useMemo(() => {
    if (mode === 'golden') return (data.queue || []).map(x => ({ key: `${x.dataset}|${x.item_id}`, title: x.input ? String(x.input).slice(0, 70) : (x.expected_tools || []).join(' → ') || x.item_id, sub: `${x.dataset} · ${x.tier}` }))
    if (mode === 'label') return (data.queue || []).map(x => ({ key: x.target, title: String(x.input || '').slice(0, 70), sub: `${x.metric} · ${x.item_id}` }))
    if (mode === 'disagreements') return (data.items || []).map(x => ({ key: `${x.run_id}|${x.item_id}|${x.metric}|${x.labeller}`, title: `${x.metric} · gap ${x.gap}`, sub: `${x.item_id} · ${x.labeller}` }))
    return []
  }, [mode, data])
  const cur = mode === 'disagreements' ? (data.items || [])[idx] : (data.queue || [])[idx]
  const target = cur && (mode === 'golden' ? `${cur.dataset}|${cur.item_id}` : mode === 'label' ? cur.target : '')

  useEffect(() => { setIdx(0); setShown(null); setNote('') }, [mode, run, dataset])
  // holding an item for fifteen minutes is what keeps two reviewers off the same one
  useEffect(() => {
    if (!target || shown) return
    claim(mode, target).then(res => { if (!res.ok && res.status === 409) { setNote(r.refusalText(res.data)); q.reload() } })
  }, [target]) // eslint-disable-line react-hooks/exhaustive-deps

  const go = useCallback(d => { setShown(null); setIdx(i => Math.max(0, Math.min(rows.length - 1, i + d))) }, [rows.length])
  const after = useCallback(() => { setShown(null); q.reload() }, [q])
  const decide = async (decision, reason) => {
    const res = await postJson('/api/eval/review/goldens', { dataset: cur.dataset, item_ids: [cur.item_id], decision, reason })
    setNote(res.ok ? `${decision === 'approved' ? 'Approved' : 'Rejected'} ${cur.item_id}` : r.refusalText(res.data))
    if (res.ok) after()
  }
  const skip = async reason => {
    const res = await claim(mode, target, { action: 'skip', reason })
    setNote(res.ok ? 'Set aside; it will not come back to you.' : r.refusalText(res.data))
    if (res.ok) after()
  }
  const submit = async (value, reason) => {
    const res = await postJson('/api/eval/review/labels', { run_id: cur.run_id, item_id: cur.item_id, metric: cur.metric, label: value, reason })
    if (res.ok) { setShown(res.data); setNote(''); return null }
    setNote(r.refusalText(res.data))
    if (res.status === 409) q.reload()
    return res.data
  }
  const onKey = e => {
    if (e.target && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return
    if (e.metaKey || e.ctrlKey || e.altKey) return
    const a = r.keyAction(e.key, { mode, kind: cur && cur.kind })
    if (!a) return
    e.preventDefault()
    if (a.type === 'next') go(1)
    else if (a.type === 'prev') go(-1)
    else if (!cur) return
    else if (a.type === 'approve') decide('approved', '')
    else if (a.type === 'reject') decide('rejected', '')
    else if (a.type === 'label' && !shown && bridge.current) bridge.current.submit(a.value)
  }

  const forbidden = q.status === 403
  return (
    <section className="space-y-3" data-testid="eval-review" aria-label="Review queue" onKeyDown={onKey}>
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <Seg label="Review" value={mode} onChange={setMode} options={r.MODES.map(([id, label]) => ({ id, label }))} />
        {mode !== 'agreement' ? <ProgressBar p={data.progress} /> : null}
      </div>
      {mode !== 'agreement' ? <p className="cc-text-label font-mono text-gray-500" data-testid="review-shortcuts">Keys: {r.SHORTCUTS[mode]}{me ? ` · reviewing as ${me}` : ''}</p> : null}
      {forbidden ? <Alert tone="info" testid="review-forbidden">Review shows stored content, so it needs the content permission.</Alert> : null}
      {q.error && !forbidden ? <Alert tone="error">{q.error}</Alert> : null}
      {data.reason === 'sealed' ? <Alert tone="info" testid="review-sealed">This workspace is Sealed: no content is kept, so there is nothing to review.</Alert> : null}
      {note ? <p className="cc-text-label font-mono text-amber-300" role="status" data-testid="review-note">{note}</p> : null}
      {mode === 'agreement' ? <EvalReviewAgreement onReview={(runId) => { setRun(runId); setMode('disagreements') }} /> : null}
      {mode !== 'agreement' && !forbidden && data.reason !== 'sealed' ? (
        <div className="grid gap-4 lg:grid-cols-[18rem_1fr]">
          <div className="space-y-2">
            {mode === 'label' ? (
              <label className="block cc-text-label font-mono text-gray-400">Run
                <select aria-label="Run to label" value={data.run_id || run} onChange={e => setRun(e.target.value)} className="mt-1 w-full px-2 py-1 rounded bg-black/30 border border-white/15 text-xs">
                  {((data.runs) || []).map(x => <option key={x.run_id} value={x.run_id}>{`${x.dataset_name} ${x.dataset_version.slice(0, 10)} | ${x.judge_model}`}</option>)}
                </select>
              </label>
            ) : null}
            {mode === 'label' && data.double_label ? <Pill tone="warn" title="Two people label each output so the people can be compared">double labelling on</Pill> : null}
            <QueueList rows={rows} selected={idx} onPick={i => { setShown(null); setIdx(i) }}
              empty={mode === 'golden' ? 'No drafts are waiting. Create some from traces or generate cases on the Datasets tab.' : mode === 'label' ? (data.reason === 'no_stored_content' ? 'The answers of this run were not stored, so there is nothing to label.' : 'Nothing is waiting for your label in this run.') : 'No human label differs from the judge yet.'} />
          </div>
          <div className="glass-card p-4 min-h-[12rem]">
            {mode === 'golden' ? <GoldenPane item={cur} reviewers={reviewers} admin={admin} onDecide={decide} onSkip={skip} onAssign={after} /> : null}
            {mode === 'label' ? <LabelPane item={cur} reviewers={reviewers} admin={admin} onSubmit={submit} onSkip={skip} onAssign={after} shown={shown} onNext={() => { after() }} bridge={bridge} /> : null}
            {mode === 'disagreements' ? <DisagreementPane item={cur} /> : null}
          </div>
        </div>
      ) : null}
    </section>
  )
}
