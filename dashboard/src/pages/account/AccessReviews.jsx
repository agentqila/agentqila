import { useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import useLoad from '../../components/ds/useLoad'
import { accountApi, reviewsApi } from '../../workspaceApi'
import {
  DECISIONS, applyButtonLabel, canApply, canClose, createBody, decisionControl, draftProblem, emptyDraft, itemRows,
  planView, progressView, refusalText, resultRows, reviewRows, scopeOptions, SCOPE_LABEL,
} from '../../ds/accessReviews'
import { AccountGate, PageHeader } from './common'

const INPUT = 'bg-white/5 border border-white/20 rounded px-2 py-1 text-xs text-gray-200 disabled:opacity-50'
const BTN = 'px-2 py-0.5 rounded bg-white/5 border border-white/15 cc-text-meta font-mono text-gray-300 hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed'
const PRIMARY = 'px-3 py-1 rounded border border-cyan-400/40 text-xs text-cyan-300 hover:bg-cyan-400/10 disabled:opacity-40 disabled:cursor-not-allowed'
const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'

const failure = e => (e && e.status ? refusalText(e.message) : (e && e.message) || 'The change failed')

export function ProgressBar({ progress }) {
  const p = progressView(progress)
  return (
    <div data-testid="review-progress">
      <div className="h-1.5 w-40 rounded bg-white/10 overflow-hidden" role="progressbar" aria-valuemin={0} aria-valuemax={100}
        aria-valuenow={p.pct} aria-label="Review progress">
        <div className="h-full bg-cyan-400/70" style={{ width: `${p.pct}%` }} />
      </div>
      <span className="cc-text-meta text-gray-500">{p.label}{p.remove ? ` · ${p.remove} to remove` : ''}</span>
    </div>
  )
}

export function ReviewsList({ reviews, now }) {
  const rows = reviewRows(reviews, now)
  if (!rows.length) return <p className="text-xs text-gray-500" data-testid="reviews-empty">No access reviews yet. Start one for the organization, a department or a workspace.</p>
  return (
    <table className="w-full text-xs" data-testid="reviews-list">
      <thead><tr><th className={TH}>Review</th><th className={TH}>Covers</th><th className={TH}>Status</th><th className={TH}>Progress</th><th className={TH}>Due</th></tr></thead>
      <tbody>
        {rows.map(r => (
          <tr key={r.id} className="border-t border-white/5">
            <td className={TD}><Link className="text-cyan-300" to={`/account/access-reviews/${r.id}`}>{r.name}</Link></td>
            <td className={`${TD} text-gray-400`}>{r.scopeLabel}</td>
            <td className={`${TD} font-mono text-gray-300`}>{r.status}</td>
            <td className={TD}><ProgressBar progress={r.progress} /></td>
            <td className={`${TD} ${r.due.overdue ? 'text-amber-300' : 'text-gray-400'}`}>{r.due.text}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export function CreateReviewForm({ options, draft, onChange, onCreate, busy, error }) {
  const problem = draftProblem(draft)
  return (
    <form className="space-y-3 border border-white/10 rounded-lg p-4" data-testid="review-create"
      onSubmit={e => { e.preventDefault(); if (!problem && !busy) onCreate() }}>
      <h2 className="text-sm font-bold text-gray-200">Start an access review</h2>
      <div className="grid gap-3 sm:grid-cols-3">
        <label className="text-xs text-gray-400 space-y-1 block">Name
          <input className={`${INPUT} w-full`} value={draft.name} maxLength={120} data-testid="review-name" autoComplete="off"
            onChange={e => onChange({ ...draft, name: e.target.value })} placeholder="Q4 access review" />
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">Covers
          <select className={`${INPUT} w-full`} value={draft.scope} data-testid="review-scope"
            onChange={e => onChange({ ...draft, scope: e.target.value })}>
            <option value="">Choose…</option>
            {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        </label>
        <label className="text-xs text-gray-400 space-y-1 block">Due
          <input type="date" className={`${INPUT} w-full`} value={draft.due} data-testid="review-due"
            onChange={e => onChange({ ...draft, due: e.target.value })} />
        </label>
      </div>
      <p className="cc-text-meta text-gray-500">The review takes a snapshot of who holds which role on that scope today. Access that follows from another assignment (an organization admin reaching every workspace) is not listed separately.</p>
      {error ? <Alert>{error}</Alert> : null}
      <div className="flex gap-2 items-center">
        <button type="submit" className={PRIMARY} disabled={!!problem || busy} title={problem || undefined} data-testid="review-start">Start review</button>
        {problem ? <span className="cc-text-meta text-gray-500" data-testid="review-problem">{problem}</span> : null}
      </div>
    </form>
  )
}

export function ReviewItemsTable({ review, items, onDecide, busy }) {
  const rows = itemRows(items)
  if (!rows.length) return <p className="text-xs text-gray-500">Nothing to review.</p>
  return (
    <table className="w-full text-xs" data-testid="review-items">
      <thead><tr><th className={TH}>Person</th><th className={TH}>Where</th><th className={TH}>Role</th><th className={TH}>Source</th><th className={TH}>Decision</th></tr></thead>
      <tbody>
        {rows.map(i => {
          const ctl = decisionControl(review, i)
          return (
            <tr key={i.id} className="border-t border-white/5">
              <td className={`${TD} font-mono text-gray-200`}>{i.principal_id}</td>
              <td className={`${TD} text-gray-300`}>{i.node_id} <span className="text-gray-600">{i.node_kind}</span></td>
              <td className={`${TD} font-mono text-gray-300`}>{i.role}</td>
              <td className={`${TD} text-gray-400`}>{i.sourceText}
                {i.note_removal ? <div className="text-amber-300" data-testid={`idp-note-${i.id}`}>{i.note_removal}</div> : null}
              </td>
              <td className={TD}>
                <select className={INPUT} aria-label={`Decision for ${i.principal_id} on ${i.node_id}`} value={ctl.value}
                  disabled={ctl.disabled || busy} title={ctl.reason || undefined} data-testid={`decision-${i.id}`}
                  onChange={e => onDecide(i, e.target.value)}>
                  {DECISIONS.map(d => <option key={d.value} value={d.value} disabled={d.value === 'pending'}>{d.label}</option>)}
                </select>
                {i.outcomeText ? <div className="cc-text-meta text-gray-400" data-testid={`outcome-${i.id}`}>{i.outcomeText}</div> : null}
              </td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}

// What applying would do, from the server's dry run: revocations, what the identity provider must change, the rest.
export function ApplyPlan({ plan }) {
  const v = planView(plan)
  if (v.empty) return <p className="text-xs text-gray-400" data-testid="plan-empty">Nothing is marked for removal.</p>
  const block = (title, rows, testid, tone) => rows.length ? (
    <div data-testid={testid}>
      <h3 className={`text-xs font-bold ${tone}`}>{title} ({rows.length})</h3>
      <ul className="mt-1 space-y-0.5 text-xs text-gray-300 list-disc pl-4">{rows.map(r => <li key={r.id}>{r.text}</li>)}</ul>
    </div>) : null
  return (
    <div className="space-y-3">
      {block('Will be revoked now', v.revoke, 'plan-revoke', 'text-red-300')}
      {block('Needs a change at the identity provider', v.idp, 'plan-idp', 'text-amber-300')}
      {block('Cannot be removed here', v.rest, 'plan-rest', 'text-gray-400')}
      <p className="cc-text-meta text-gray-500">A workspace's last admin is never removed. Access that a group gives is never removed here.</p>
    </div>
  )
}

export function ResultList({ results }) {
  const rows = resultRows(results)
  if (!rows.length) return null
  return (
    <ul className="text-xs text-gray-300 space-y-0.5" data-testid="apply-results">
      {rows.map(r => <li key={r.item_id}><span className="font-mono">{r.principal}</span> on {r.node_id}: {r.word}{r.detail ? ` (${r.detail})` : ''}</li>)}
    </ul>
  )
}

function ReviewDetail({ reviewId }) {
  const [{ data, loading, error }, reload] = useLoad(() => reviewsApi.get(reviewId), [reviewId])
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [fail, setFail] = useState('')
  const [dialog, setDialog] = useState(null)
  const [results, setResults] = useState(null)
  const review = data && data.review
  const items = (data && data.items) || []

  const decide = async (item, decision) => {
    setBusy(true); setFail(''); setMessage('')
    try { await reviewsApi.decide(reviewId, item.id, decision) } catch (e) { setFail(failure(e)) } finally { setBusy(false); reload() }
  }
  const openApply = async () => {
    setFail('')
    try { setDialog({ kind: 'apply', plan: await reviewsApi.plan(reviewId) }) } catch (e) { setFail(failure(e)) }
  }
  return (
    <div className="space-y-4" data-testid="review-detail">
      <PageHeader title={review ? review.name : 'Access review'}>
        <Link className="text-xs font-mono text-cyan-300" to="/account/access-reviews">All reviews →</Link>
      </PageHeader>
      {error ? <Alert>{error}</Alert> : null}
      {loading && !data ? <p className="text-xs text-gray-500" role="status">Loading…</p> : null}
      {fail ? <Alert testid="review-failure">{fail}</Alert> : null}
      {message ? <p className="text-xs text-emerald-300" role="status">{message}</p> : null}
      {review ? (
        <>
          <div className="flex flex-wrap items-center gap-4">
            <span className="text-xs text-gray-400">{SCOPE_LABEL[review.scope_kind]}: <span className="font-mono text-gray-200">{review.scope_id}</span> · {review.status}</span>
            <ProgressBar progress={review.progress} />
            <span className="ml-auto flex gap-2">
              <button type="button" className={BTN} disabled={!canClose(review) || busy} data-testid="review-close"
                onClick={() => setDialog({ kind: 'close' })}>Close review</button>
              <button type="button" className={PRIMARY} disabled={!canApply(review, items) || busy} data-testid="review-apply"
                title={review.status === 'open' ? 'Close the review first' : undefined} onClick={openApply}>Apply removals</button>
            </span>
          </div>
          <ReviewItemsTable review={review} items={items} onDecide={decide} busy={busy} />
          {results ? <ResultList results={results} /> : null}
        </>
      ) : null}
      {dialog && dialog.kind === 'close' ? (
        <ConfirmDialog title="Close this review?" confirmLabel="Close review"
          body={<span>{progressView(review.progress).pending} line(s) are still undecided; they stay undecided and nothing is removed for them. After closing, decisions cannot be changed.</span>}
          onConfirm={() => reviewsApi.close(reviewId)}
          onClose={out => { setDialog(null); if (out) setMessage('Review closed'); reload() }} />
      ) : null}
      {dialog && dialog.kind === 'apply' ? (
        <ConfirmDialog title="Apply the removals?" danger confirmLabel={applyButtonLabel(dialog.plan)}
          body={<ApplyPlan plan={dialog.plan} />}
          onConfirm={() => reviewsApi.apply(reviewId)}
          onClose={out => { setDialog(null); if (out) { setResults(out.results || []); setMessage('Removals applied') } reload() }} />
      ) : null}
    </div>
  )
}

function ReviewsHome() {
  const [{ data, loading, error }, reload] = useLoad(() => reviewsApi.list(), [])
  const [{ data: scopes }] = useLoad(() => Promise.all([accountApi.departments().catch(() => []), accountApi.workspaces().catch(() => [])]), [])
  const options = useMemo(() => scopeOptions({ departments: scopes && scopes[0], workspaces: scopes && scopes[1] }), [scopes])
  const [draft, setDraft] = useState(emptyDraft())
  const [busy, setBusy] = useState(false)
  const [error2, setError2] = useState('')
  const nav = useNavigate()
  const create = async () => {
    setBusy(true); setError2('')
    try {
      const out = await reviewsApi.create(createBody(draft))
      setDraft(emptyDraft())
      nav(`/account/access-reviews/${out.review.id}`)
    } catch (e) { setError2(failure(e)); reload() } finally { setBusy(false) }
  }
  return (
    <div className="space-y-4" data-testid="account-access-reviews">
      <PageHeader title="Access reviews" />
      <p className="text-xs text-gray-500">Who has access that nobody has reviewed? Start a review for a scope, decide Keep or Remove for each person, close it, then apply the removals. Access that comes from an identity provider group is changed there, never here.</p>
      <CreateReviewForm options={options} draft={draft} onChange={setDraft} onCreate={create} busy={busy} error={error2} />
      {error ? <Alert>{error}</Alert> : null}
      {loading && !data ? <p className="text-xs text-gray-500" role="status">Loading…</p> : null}
      {data ? <ReviewsList reviews={data} /> : null}
    </div>
  )
}

function Page() {
  const { reviewId } = useParams()
  return reviewId ? <ReviewDetail reviewId={reviewId} /> : <ReviewsHome />
}

export default function AccessReviews() {
  return <AccountGate><Page /></AccountGate>
}
