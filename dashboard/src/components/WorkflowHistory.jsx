import React, { useEffect, useId, useRef, useState } from 'react'
import InfoTip from './ds/InfoTip'
import { apiFetch } from '../api'
import { useStore } from '../store'
import { originText, runCountText, runCountsText, diffText, noticeText, approvalText, canPromote, promotionsText, PROMOTION_TARGETS, APPROVAL_POLICY_HELP, APPROVAL_POLICY_LABEL } from '../ds/workflowCapture'
import { choiceRows } from '../ds/enumOptions'

export const WORKFLOW_EMPTY = 'No stored workflows in this workspace. Create a workflow to start its revision history.'
const empty = () => ({ schema: 1, messages: [{ role: 'user', content: '' }], events: [], configuration: {}, case: null })
const uuid = () => {
  const b = crypto.getRandomValues(new Uint8Array(16)); b[6] = (b[6] & 15) | 64; b[8] = (b[8] & 63) | 128
  const h = Array.from(b, n => n.toString(16).padStart(2, '0')).join('')
  return `${h.slice(0,8)}-${h.slice(8,12)}-${h.slice(12,16)}-${h.slice(16,20)}-${h.slice(20)}`
}

/* One revision's metadata line: origin (captured or supplied, captured labelled "reproduction, not exact replay"),
   counts, review and content state, and "N runs on this version". */
export function RevisionSummary({ v }) {
  return <span data-testid="workflow-revision" data-origin={v.origin === 'captured' ? 'captured' : 'supplied'}>Revision {v.ordinal}: <code>{v.version_id}</code> · {originText(v)} · {runCountText(v.run_count)} · {v.message_count} messages · {v.event_count} events · {v.reviewer_ref ? 'Approved for this revision' : 'Unreviewed'} · {v.content_available ? 'Encrypted content available' : 'Metadata only or content expired/deleted'}{runCountsText(v.last_run_counts) && <span data-testid="workflow-run-counts" className="block">{runCountsText(v.last_run_counts)}</span>}</span>
}

/* Why content capture stopped or was refused in this workspace (fixed codes from the store, no content). */
export function CaptureNotices({ notices }) {
  if (!notices || !notices.length) return null
  return <div role="note" className="space-y-1" data-testid="workflow-capture-notices"><h3 className="font-semibold">Capture notices</h3>
    <ul className="list-disc pl-5">{notices.map(n => <li key={n.code}>{noticeText(n)}</li>)}</ul></div>
}

/* The content-free definition diff: names the changed part (system prompt, tools, model or settings). */
export function DefinitionDiff({ diff }) {
  if (!diff) return null
  return <p role="status" data-testid="workflow-definition-diff">Revision {diff.ordinal} → revision {diff.other_ordinal}: {diffText(diff)}</p>
}

/* Slice 4: one version's approval state with Approve and Promote. Promotion is refused by the server without an
   approval for this version's digest; the buttons only reflect that. */
export function VersionApproval({ state, canWrite, busy, onLoad, onApprove, onPromote }) {
  const [target, setTarget] = useState('baseline')
  if (!state) return <button disabled={busy} onClick={onLoad}>Approval and promotion</button>
  return <div className="space-y-1" data-testid="workflow-approval" data-approved={state.approval ? 'yes' : 'no'}>
    <p role="status">{approvalText(state)} {promotionsText(state)}</p>
    <div className="flex flex-wrap gap-2 items-end">
      {!state.approval && <button disabled={busy || !canWrite} onClick={onApprove}>Approve this version</button>}
      <label>Promote to<select className="block bg-gray-900 p-2" value={target} onChange={e => setTarget(e.target.value)}>{PROMOTION_TARGETS.map(t => <option key={t.value} value={t.value}>{t.label}</option>)}</select></label>
      <button disabled={busy || !canWrite || !canPromote(state)} onClick={() => onPromote(target)}>Promote</button>
    </div>
  </div>
}

/* Slice 4: the workspace approval policy. Admins (config permission) change it; others see it. */
export function ApprovalPolicySetting({ policy, canConfig, busy, onChange }) {
  const id = useId()
  if (!policy) return null
  // The choices come from the API (`options`, the store's closed list); only their wording is here.
  const rows = choiceRows((policy.options || []).map(v => ({ value: v, label: APPROVAL_POLICY_LABEL[v] || v })), policy.policy)
  const unknown = rows.some(o => o.unknown && o.value === policy.policy)
  return <div className="space-y-1" data-testid="workflow-approval-policy"><h3 className="font-semibold">Approval policy <InfoTip label="About the approval policy">{APPROVAL_POLICY_HELP}</InfoTip></h3>
    <label>Policy for this workspace<select className="block bg-gray-900 p-2" value={policy.policy} disabled={busy || !canConfig}
      aria-invalid={unknown ? 'true' : undefined} aria-describedby={unknown ? `${id}-unknown` : undefined} onChange={e => onChange(e.target.value)}>
      {rows.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
    {unknown && <p id={`${id}-unknown`} data-testid="workflow-approval-policy-unknown">{policy.policy} is not a known option: it is kept as stored.</p>}
    {!canConfig && <p>Only an administrator can change the approval policy.</p>}
  </div>
}

export default function WorkflowHistory() {
  const promptId = useId(), snapshotId = useId()
  const permissions = useStore(s => s.permissions)
  const user = useStore(s => s.user)
  const canWrite = !!permissions?.includes('write'), canContent = !!permissions?.includes('content'), canDelete = !!permissions?.includes('config')
  const [workflows, setWorkflows] = useState(null), [versions, setVersions] = useState([])
  const [workflow, setWorkflow] = useState(''), [version, setVersion] = useState(null)
  const [draft, setDraft] = useState(''), [parent, setParent] = useState(null)
  const [capture, setCapture] = useState(false), [days, setDays] = useState('30')
  const [busy, setBusy] = useState(false), [message, setMessage] = useState('')
  const [experiments, setExperiments] = useState([]), [result, setResult] = useState(null)
  const [compare, setCompare] = useState('')
  const [notices, setNotices] = useState([]), [defA, setDefA] = useState(''), [defB, setDefB] = useState(''), [defDiff, setDefDiff] = useState(null)
  const [open, setOpen] = useState(false)
  const [approvals, setApprovals] = useState({}), [policy, setPolicy] = useState(null)
  const revision = useRef(0), controllers = useRef(new Set())
  useEffect(() => () => { revision.current++; controllers.current.forEach(c => c.abort()) }, [])
  useEffect(() => {
    revision.current++; controllers.current.forEach(c => c.abort())
    setDraft(''); setVersion(null); setResult(null); setCapture(false); setBusy(false); setWorkflows(null); setVersions([]); setWorkflow(''); setExperiments([])
  }, [user?.username, user?.sub, user?.role, permissions?.join('|')])
  // Deep link from a run's "Workflow version" link: ?workflow=<id>&version=<id> opens this panel on that workflow.
  useEffect(() => {
    if (typeof window === 'undefined') return
    const q = new URLSearchParams(window.location.search), id = q.get('workflow')
    if (!id || !/^[0-9a-f-]{36}$/i.test(id)) return
    setOpen(true); setDefA(q.get('version') || ''); select(id)
  }, [user?.username, user?.sub])  // eslint-disable-line react-hooks/exhaustive-deps
  const base = id => `/api/workbench/workflows/${id}/versions`
  const call = async (url, body, method = 'GET') => {
    const c = new AbortController(); controllers.current.add(c)
    try {
      const r = await apiFetch(url, { signal: c.signal, method, ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) })
      let data
      try { data = await r.json() } catch { throw new Error('The workflow response could not be read. Please retry.') }
      if (r.status === 401 || r.status === 403) { setDraft(''); setVersion(null); setResult(null) }
      if (!r.ok) throw new Error(data.error || 'workflow_operation_unavailable')
      return data
    } finally { controllers.current.delete(c) }
  }
  const act = async fn => {
    const current = ++revision.current
    setBusy(true); setMessage(''); setResult(null)
    try { await fn(() => revision.current === current) }
    catch (e) { if (current === revision.current && e.name !== 'AbortError') setMessage(e.message?.includes('key_required') || e.message?.includes('encryption_unavailable') ? 'Encrypted storage is unavailable. Ask an administrator to configure the workflow keys.' : e.message || 'Workflow operation failed. Retry after checking access and server configuration.') }
    finally { if (current === revision.current) setBusy(false) }
  }
  const history = async id => {
    const d = await call(base(id)); setVersions(d.versions); return d.versions
  }
  const select = id => act(async alive => {
    setApprovals({}); setWorkflow(id); setVersion(null); setDraft(''); setCapture(false); setExperiments([]); setCompare(''); setDefDiff(null)
    const d = await call(base(id)); if (alive()) setVersions(d.versions)
  })
  const approval = id => act(async alive => { const d = await call(`${base(workflow)}/${id}/approval`); if (alive()) setApprovals(a => ({ ...a, [id]: d })) })
  const load = v => act(async alive => {
    const [row, runs] = await Promise.all([call(`${base(workflow)}/${v.version_id}?content=1`), call(`${base(workflow)}/${v.version_id}/experiments`)])
    if (!alive()) return
    setVersion(row); setParent(row.version_id); setDraft(JSON.stringify(row.snapshot, null, 2)); setCapture(false); setExperiments(runs.experiments)
  })
  let prompt = ''
  try { prompt = JSON.parse(draft).messages?.findLast(m => m.role === 'user')?.content || '' } catch { /* draft editor reports parsing errors on save */ }
  const changePrompt = text => {
    try {
      const d = JSON.parse(draft), i = d.messages.findLastIndex(m => m.role === 'user')
      if (i < 0) d.messages.push({ role: 'user', content: text }); else d.messages[i] = { ...d.messages[i], content: text }
      if (d.case) d.case.input = text
      setDraft(JSON.stringify(d, null, 2))
    } catch { setMessage('Fix the workflow JSON before editing the prompt field.') }
  }
  return <details className="glass-card p-4 cc-text-body" data-testid="workflow-history" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary className="cursor-pointer font-semibold">Encrypted workflow history</summary>
    <div className="space-y-4 pt-4">
      <p>Content stays off until you enable encrypted capture. <InfoTip label="About encrypted workflow history">Prompts, responses, conversation, tool events and configuration can be kept as immutable revisions. Content stays off until you explicitly enable encrypted capture. Keys remain with the application or its configured key service.</InfoTip></p>
      <div className="flex flex-wrap gap-3">
        <button disabled={busy} onClick={() => act(async alive => { const d = await call('/api/workbench/workflows'); if (alive()) setWorkflows(d.workflows)
          try { const n = await call('/api/workbench/workflow-capture/notices'); if (alive()) setNotices(n.notices) } catch { /* notices are informative; history stays usable */ }
          try { const p = await call('/api/workbench/workflow-approval-policy'); if (alive()) setPolicy(p) } catch { /* policy is shown when readable */ } })}>Load workflow history</button>
        <button disabled={busy || !canWrite} onClick={() => { setWorkflow(uuid()); setVersions([]); setVersion(null); setParent(null); setDraft(JSON.stringify(empty(), null, 2)); setCapture(false); setExperiments([]); setMessage('') }}>Create workflow</button>
      </div>
      <CaptureNotices notices={notices} />
      <ApprovalPolicySetting policy={policy} canConfig={canDelete} busy={busy} onChange={value => act(async alive => {
        const p = await call('/api/workbench/workflow-approval-policy', { policy: value }, 'PUT'); if (alive()) { setPolicy(p); setApprovals({}) } })} />
      {workflows?.length === 0 && <p>{WORKFLOW_EMPTY}</p>}
      {!!workflows?.length && <label>Stored workflow<select className="block bg-gray-900 p-2" value={workflow} disabled={busy} onChange={e => { if (e.target.value) select(e.target.value) }}><option value="">Choose a workflow</option>{workflows.map(w => <option key={w.workflow_id} value={w.workflow_id}>{w.workflow_id}</option>)}</select></label>}
      {workflow && <p className="break-all">Workflow: <code>{workflow}</code></p>}
      {!!versions.length && <div className="space-y-2"><h3 className="font-semibold">Revisions</h3>{versions.map(v => <div key={v.version_id} className="flex flex-wrap gap-3 items-center">
        <RevisionSummary v={v} />
        <button disabled={busy || !canContent || !v.content_available} onClick={() => load(v)}>Reveal / edit revision {v.ordinal}</button>
        <VersionApproval state={approvals[v.version_id]} canWrite={canWrite} busy={busy}
          onLoad={() => approval(v.version_id)}
          onApprove={() => act(async alive => { const d = await call(`${base(workflow)}/${v.version_id}/approve`, {}, 'POST'); if (alive()) setApprovals(a => ({ ...a, [v.version_id]: d })) })}
          onPromote={target => act(async alive => { const d = await call(`${base(workflow)}/${v.version_id}/promote`, { target }, 'POST'); if (alive()) { setApprovals(a => ({ ...a, [v.version_id]: d })); setMessage('Version promoted.') } })} />
      </div>)}</div>}
      {versions.length > 1 && <div className="space-y-2" data-testid="workflow-definition-compare"><h3 className="font-semibold">What changed in the agent definition <InfoTip label="About the definition comparison">Names the changed part (system prompt, tools, model or settings) from stored digests only. No content is shown.</InfoTip></h3>
        <div className="flex flex-wrap gap-3 items-end">
          <label>From revision<select className="block bg-gray-900 p-2" value={defA} onChange={e => setDefA(e.target.value)}><option value="">Choose a revision</option>{versions.map(v => <option value={v.version_id} key={v.version_id}>Revision {v.ordinal}</option>)}</select></label>
          <label>To revision<select className="block bg-gray-900 p-2" value={defB} onChange={e => setDefB(e.target.value)}><option value="">Choose a revision</option>{versions.filter(v => v.version_id !== defA).map(v => <option value={v.version_id} key={v.version_id}>Revision {v.ordinal}</option>)}</select></label>
          <button disabled={busy || !defA || !defB || defA === defB} onClick={() => act(async alive => { const d = await call(`${base(workflow)}/${defA}/definition-diff?other=${encodeURIComponent(defB)}`); if (alive()) setDefDiff(d) })}>Name what changed</button>
        </div>
        <DefinitionDiff diff={defDiff} />
      </div>}
      {draft && <div className="space-y-3">
        <p>Saving creates a new immutable revision. <InfoTip label="About revisions">Saving creates a new immutable revision. Approval applies only to the revision reviewed. Older revisions remain available until their content expires or is deleted.</InfoTip></p>
        <label className="block" htmlFor={promptId}>User prompt</label><textarea id={promptId} autoComplete="off" spellCheck={false} className="block w-full bg-gray-900 border border-gray-600 rounded p-2" rows={3} value={prompt} disabled={busy || !canWrite} onChange={e => changePrompt(e.target.value)} />
        <label className="block" htmlFor={snapshotId}>Complete workflow snapshot (conversation, responses, events, configuration and optional supported case)</label><textarea id={snapshotId} autoComplete="off" spellCheck={false} className="block w-full bg-gray-900 border border-gray-600 rounded p-2 font-mono" rows={12} value={draft} disabled={busy || !canWrite} onChange={e => setDraft(e.target.value)} />
        <label className="block"><input type="checkbox" checked={capture} disabled={busy || !canContent} onChange={e => setCapture(e.target.checked)} /> I am authorized to store this content encrypted, including the user prompt and responses.</label>
        <label>Content retention (days, 1–365)<input type="number" min="1" max="365" className="block bg-gray-900 p-2" value={days} onChange={e => setDays(e.target.value)} /></label>
        <button disabled={busy || !canWrite} onClick={() => act(async alive => {
          let snapshot
          try { snapshot = JSON.parse(draft) } catch { throw new Error('Invalid workflow JSON. Fix it before saving.') }
          const saved = await call(base(workflow), { snapshot, parent_version: parent, capture_content: capture, retention_days: Number(days) }, 'POST')
          if (!alive()) return
          setVersion(saved); setParent(saved.version_id); setDraft(''); setCapture(false); await history(workflow)
          setWorkflows((await call('/api/workbench/workflows')).workflows); setMessage('Immutable revision saved. Reveal it to review or create another revision.')
        })}>Save new revision</button>
      </div>}
      {version && <div className="space-y-3">
        <p>Selected revision: <code>{version.version_id}</code> · {version.reviewer_ref ? 'Approved' : 'Unreviewed'}</p>
        <button disabled={busy || !canWrite || !canContent || !!version.reviewer_ref || !draft} onClick={() => act(async alive => { await call(`${base(workflow)}/${version.version_id}/review`, {}, 'POST'); const row = await call(`${base(workflow)}/${version.version_id}?content=1`); if (alive()) { setVersion(row); await history(workflow); setMessage('Revision approved. Any new revision needs a new approval.') } })}>Approve selected revision as a distinct reviewer</button>
        <label>Compare against revision<select className="block bg-gray-900 p-2" value={compare} onChange={e => setCompare(e.target.value)}><option value="">Choose a revision</option>{versions.filter(v => v.version_id !== version.version_id && v.content_available).map(v => <option value={v.version_id} key={v.version_id}>Revision {v.ordinal}</option>)}</select></label>
        <button disabled={busy || !canContent || !compare} onClick={() => act(async () => { const d = await call(`${base(workflow)}/${version.version_id}/compare?other=${encodeURIComponent(compare)}`); setResult(d) })}>Compare revision changes</button>
        <p>Run an approved revision using <code>cc-workbench run-version --server … --workspace … --workflow {workflow} --version {version.version_id} --allow-model-calls</code> <InfoTip label="About running a revision">Run it with a private local adapter key and explicit content opt-in. The command uses content in memory and stores its report encrypted on the application server.</InfoTip></p>
        {experiments.map(e => <div key={e.experiment_id}><button disabled={busy || !canContent} onClick={() => act(async () => setResult(await call(`${base(workflow)}/${version.version_id}/experiments/${e.experiment_id}`)))}>View encrypted report {e.experiment_id}</button><span> · Pinned revision · Operator-supplied execution evidence</span></div>)}
        {canDelete && <details><summary>Delete stored content</summary><p>This permanently removes this revision's ciphertext and reports. Immutable revision metadata remains.</p><button disabled={busy} onClick={() => act(async () => { await call(`${base(workflow)}/${version.version_id}/content`, null, 'DELETE'); setDraft(''); setVersion(null); setExperiments([]); await history(workflow); setMessage('Encrypted content and reports deleted.') })}>Permanently delete selected revision content and reports</button></details>}
      </div>}
      {busy && <p role="status">Working…</p>}
      {message && <p role="status">{message}</p>}
      {result && <div><p>Imported experiment evidence is operator supplied. It does not authorize production promotion.</p><pre className="overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(result, null, 2)}</pre></div>}
    </div>
  </details>
}
