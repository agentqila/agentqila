import { useCallback, useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import EmptyState from '../../components/ds/EmptyState'
import Modal from '../../components/ds/Modal'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import { AccountGate, PageHeader } from './common'
import { CommunityView, ItemDetails } from './Community'
import { catalogQuery, installAction } from '../../ds/communityView'
import { adminModeOf } from '../../ds/adminLayout'
import { targetChoices } from '../../ds/scopeLadders'
import { accountApi } from '../../workspaceApi'
import { KIND_LABELS, SCOPE_LABELS, actionsFor, integrityChip, parseManifestText, refusalLine, requestLine, riskLine, scopeChoices, statusChip } from '../../ds/extensionsView'

// Admin console > Extensions (Platform settings): what is installed, what each asks for, who published it, whether it is
// verified, and where it is enabled. The Rust core decides everything (cc-ext): validation, risk, integrity, the lifecycle and who may
// approve. This page renders `GET /api/extensions` and sends the admin's choice; every change is audited first by the server.
// Extension code never runs in this page: a pack is data, a connector is a server of its own.

async function send(method, path, body) {
  try {
    const r = await apiFetch(path, { method, keepSession: true, headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
    let data = {}
    try { data = await r.json() } catch { data = {} }
    return { status: r.status, data }
  } catch {
    return { status: 0, data: { error: 'The request failed.' } }
  }
}

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const SELECT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'
const TONE = { ok: 'text-emerald-300 border-emerald-500/40', warn: 'text-amber-300 border-amber-500/40', info: 'text-sky-300 border-sky-500/40', off: 'text-gray-400 border-white/15' }

export function Chip({ tone, children, testid }) {
  return <span data-testid={testid} className={`inline-block px-2 py-0.5 rounded-full border cc-text-meta ${TONE[tone] || TONE.off}`}>{children}</span>
}

/** The permission review: every permission in plain words with its risk, the integrity label, and what a pack applies. */
export function ReviewBody({ ext }) {
  const items = ext.permissions || []
  const problems = (ext.integrity && ext.integrity.problems) || []
  return (
    <div className="space-y-3 px-5 py-4 text-sm text-gray-300" data-testid="extension-review">
      <p>{riskLine(ext)}</p>
      <ul className="space-y-1" aria-label="Permissions">
        {items.map(p => (
          <li key={p.permission} className="flex items-start gap-2" data-testid={`perm-${p.permission}`}>
            <span className={p.risky ? 'text-amber-300' : 'text-gray-500'} aria-hidden="true">{p.risky ? '!' : '·'}</span>
            <span><code className="text-xs text-gray-200">{p.permission}</code>{p.risky ? <span className="ml-2 text-amber-300 text-xs">risky</span> : null}<br /><span className="text-xs text-gray-400">{p.words}</span></span>
          </li>
        ))}
      </ul>
      <p className="text-xs"><Chip tone={integrityChip(ext).tone}>{integrityChip(ext).text}</Chip> <span className="text-gray-400">{ext.label}</span></p>
      {problems.length ? <Alert tone="error" title="Integrity problems">{problems.map(p => p.message).join(' ')}</Alert> : null}
      {ext.egress_hosts && ext.egress_hosts.length ? <p className="text-xs text-gray-400">May contact only: {ext.egress_hosts.join(', ')}.</p> : null}
    </div>
  )
}

function Row({ ext, shared, busy, onAct, onReview, options }) {
  const [scope, setScope] = useState('instance')
  const [target, setTarget] = useState('')
  const targets = targetChoices(options, scope)  // a department or workspace to enable it for: the ones the server says may be administered
  const chosen = targets.some(t => t.value === target) ? target : (targets[0] ? targets[0].value : '')
  const enableBody = scope === 'department' ? { scope, department_id: chosen, confirm: true } : scope === 'workspace' ? { scope, workspace_id: chosen, confirm: true } : { scope, confirm: true }
  const a = actionsFor(ext)
  const sc = statusChip(ext)
  const ic = integrityChip(ext)
  return (
    <li className="glass-card p-4 space-y-2" data-testid={`extension-${ext.extension_id}`}>
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white">{ext.name} <span className="text-xs font-mono text-gray-400">{ext.extension_id} {ext.version}</span></h3>
        <div className="flex gap-2 flex-wrap">
          <Chip tone="info">{KIND_LABELS[ext.kind] || ext.kind}</Chip>
          <Chip tone={sc.tone} testid="extension-status">{sc.text}</Chip>
          <Chip tone={ic.tone}>{ic.text}</Chip>
          {ext.risky ? <Chip tone="warn">Risky permissions</Chip> : null}
        </div>
      </div>
      <p className="text-xs text-gray-400">{riskLine(ext)}{ext.enabled && ext.enabled.length ? ` Enabled for: ${ext.enabled.map(e => (e.scope === 'instance' ? 'this install' : `${e.scope} ${e.scope_id}`)).join(', ')}.` : ''}</p>
      <div className="flex gap-2 flex-wrap items-center">
        <button type="button" className={BTN} onClick={() => onReview(ext)} data-testid="extension-review-btn">Review permissions</button>
        {a.enable ? (
          <>
            {shared ? (
              <select aria-label={`Scope for ${ext.name}`} className={SELECT} value={scope} onChange={e => setScope(e.target.value)}>
                {scopeChoices(shared).map(s => <option key={s} value={s}>{SCOPE_LABELS[s]}</option>)}
              </select>
            ) : null}
            {shared && (scope === 'department' || scope === 'workspace') ? (
              <select aria-label={`${scope === 'department' ? 'Department' : 'Workspace'} for ${ext.name}`} className={SELECT} value={chosen} onChange={e => setTarget(e.target.value)} data-testid="extension-scope-target">
                {targets.length === 0 ? <option value="">None you may administer</option> : null}
                {targets.map(t => <option key={t.value} value={t.value}>{t.label}</option>)}
              </select>
            ) : null}
            <button type="button" className={BTN} disabled={busy || (scope !== 'instance' && scope !== 'org' && !chosen)} onClick={() => onAct(ext, 'enable', enableBody)} data-testid="extension-enable">Enable</button>
          </>
        ) : null}
        {a.disable ? <button type="button" className={BTN} disabled={busy} onClick={() => onAct(ext, 'disable', { scope: 'all' })}>Disable</button> : null}
        {a.unkill ? <button type="button" className={BTN} disabled={busy} onClick={() => onAct(ext, 'unkill', {})}>Lift kill</button> : null}
        {a.kill ? <button type="button" className={`${BTN} text-red-300`} disabled={busy} onClick={() => onAct(ext, 'kill', {}, true)} data-testid="extension-kill">Stop now</button> : null}
        {a.remove ? <button type="button" className={`${BTN} text-red-300`} disabled={busy} onClick={() => onAct(ext, 'remove', {}, true)}>Remove</button> : null}
      </div>
    </li>
  )
}

function Requests({ requests, me, busy, onDecide }) {
  const list = (requests || []).filter(r => r.state === 'pending')
  if (!list.length) return null
  return (
    <section className="space-y-2" aria-label="Waiting for approval" data-testid="extension-requests">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Waiting for a second administrator</h2>
      <ul className="space-y-2">
        {list.map(r => (
          <li key={r.state_id} className="glass-card p-3 flex items-center justify-between gap-3 flex-wrap">
            <span className="text-xs text-gray-300">{requestLine(r)}</span>
            <span className="flex gap-2">
              <button type="button" className={BTN} disabled={busy || r.requested_by === me} title={r.requested_by === me ? 'You cannot approve your own request' : undefined} onClick={() => onDecide(r, 'approve')}>Approve</button>
              <button type="button" className={BTN} disabled={busy} onClick={() => onDecide(r, 'reject')}>Reject</button>
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}

function InstallPanel({ onChecked, onInstall, busy }) {
  const [text, setText] = useState('')
  const [local, setLocal] = useState(null)
  const readFile = e => {
    const f = e.target.files && e.target.files[0]
    if (!f) return
    const rd = new FileReader()
    rd.onload = () => setText(String(rd.result || ''))
    rd.readAsText(f)
  }
  const parsed = parseManifestText(text)
  return (
    <section className="space-y-2" aria-label="Install an extension" data-testid="extension-install">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Install</h2>
      <p className="text-xs text-gray-400">Paste a manifest (<code>cc-extension.json</code>) or choose the file. Nothing is fetched from a URL: the manifest you give is the one that is checked. Installing runs no code and does not enable it.</p>
      <label className="block text-xs text-gray-300" htmlFor="extension-manifest">Manifest</label>
      <textarea id="extension-manifest" className="w-full h-32 bg-black/30 border border-white/10 rounded p-2 text-xs font-mono text-gray-200" value={text} onChange={e => { setText(e.target.value); setLocal(null) }} data-testid="extension-manifest" />
      <div className="flex gap-2 items-center flex-wrap">
        <input type="file" accept=".json,application/json" aria-label="Choose a manifest file" onChange={readFile} className="text-xs text-gray-300" />
        <button type="button" className={BTN} disabled={busy || !!parsed.error} onClick={async () => setLocal(await onChecked(parsed.manifest))} data-testid="extension-check">Check</button>
        <button type="button" className={BTN} disabled={busy || !!parsed.error} onClick={() => onInstall(parsed.manifest)} data-testid="extension-install-btn">Install</button>
        {text && parsed.error ? <span className="text-xs text-amber-300" role="status">{parsed.error}</span> : null}
      </div>
      {local ? (local.problems && local.problems.length
        ? <Alert tone="error" title="The manifest is not valid" testid="extension-problems"><ul>{local.problems.map((p, i) => <li key={i}><code>{p.path || '(manifest)'}</code>: {p.message}</li>)}</ul></Alert>
        : <div className="glass-card"><ReviewBody ext={{ permissions: (local.classify && local.classify.items) || [], integrity: local.integrity, label: local.integrity && local.integrity.label, egress_hosts: local.classify && local.classify.egress_hosts }} /></div>) : null}
    </section>
  )
}

/** The page body, from plain props (the tests render it for each state). */
export function ExtensionsView({ data, err, notice, busy, me, mode, review, confirm, onRetry, onAct, onReview, onDecide, onCheck, onInstall, onCloseReview, onConfirm, onCloseConfirm, onDismiss,
  tab = 'installed', onTab, scopeOptions = null, community, communityReview, onCommunityReview, onCommunityInstall, onCloseCommunityReview }) {
  const off = data && !(data.flags && data.flags.extensions)
  const showCommunity = tab === 'community' && !!community
  return (
    <div className="space-y-4" data-testid="account-extensions">
      <PageHeader title="Extensions" />
      <p className="text-xs text-gray-400">Extensions add connectors, dashboards and widgets that this product does not ship. Each lists what it asks for; you review that, then enable it where you want it. Every change is written to the audit log first.</p>
      <p className="text-xs text-gray-500">
        <Link to="/account/features" className="text-cyan-300 hover:text-cyan-200">Features</Link> switches extensions on or off. <Link to={mode === 'plain' ? '/admin/audit' : '/account/audit'} className="text-cyan-300 hover:text-cyan-200" data-testid="extension-audit-link">Open the audit trail</Link>.
      </p>
      {notice ? <Alert tone={notice.tone} testid="extension-notice" onDismiss={onDismiss}>{notice.text}</Alert> : null}
      {err ? <Alert tone="error" title="Could not load the extensions" testid="extension-error" action={<button type="button" className={BTN} onClick={onRetry}>Retry</button>}>{err}</Alert> : null}
      {!data && !err ? <div data-testid="extension-loading" aria-busy="true"><LoadingSkeleton rows={4} /></div> : null}
      {off ? <Alert tone="info" testid="extension-off">Extensions are switched off for this install, so nothing can be installed or enabled. Stop, disable and remove still work.</Alert> : null}
      {onTab ? (
        <div role="tablist" aria-label="Extensions" className="flex gap-1 border-b border-white/10" data-testid="extension-tabs">
          {[['installed', 'Installed'], ['community', 'Community']].map(([id, label]) => (
            <button key={id} type="button" role="tab" id={`extension-tab-${id}`} aria-selected={tab === id} onClick={() => onTab(id)} data-testid={`extension-tab-${id}`}
              className={`px-3 py-1.5 text-xs font-semibold border-b-2 -mb-px ${tab === id ? 'border-cyan-400 text-cyan-200' : 'border-transparent text-gray-400 hover:text-gray-200'}`}>{label}</button>
          ))}
        </div>
      ) : null}
      {showCommunity ? <CommunityView {...community} busy={busy} onReview={onCommunityReview} /> : null}
      {!showCommunity && data ? <Requests requests={data.requests} me={me} busy={busy} onDecide={onDecide} /> : null}
      {!showCommunity && data && !data.extensions.length ? <EmptyState title="No extensions installed" body="Install a declarative pack or a connector below, or scaffold your own with the command line (agentqila ext init)." testid="extension-empty" /> : null}
      {!showCommunity && data && data.extensions.length ? <ul className="space-y-2" aria-label="Installed extensions">{data.extensions.map(e => <Row key={e.extension_id} ext={e} shared={!!data.shared} busy={busy} onAct={onAct} onReview={onReview} options={scopeOptions} />)}</ul> : null}
      {!showCommunity && data ? <InstallPanel busy={busy || off} onChecked={onCheck} onInstall={onInstall} /> : null}
      {communityReview ? (
        <Modal title={`Review before installing: ${communityReview.title}`} onClose={onCloseCommunityReview} testid="community-review-dialog" wide>
          <ItemDetails item={communityReview} />
          <ReviewBody ext={{ permissions: communityReview.permissions, integrity: communityReview.integrity, label: communityReview.label, egress_hosts: communityReview.egress_hosts }} />
          <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
            <button type="button" data-autofocus className={BTN} onClick={onCloseCommunityReview}>Cancel</button>
            <button type="button" className={BTN} disabled={busy || installAction(communityReview, data && data.flags).disabled} onClick={() => onCommunityInstall(communityReview)} data-testid="community-install">
              {communityReview.state === 'update_available' ? 'Update (does not enable it)' : 'Install (does not enable it)'}
            </button>
          </div>
        </Modal>
      ) : null}
      {review ? (
        <Modal title={`Permissions: ${review.name}`} onClose={onCloseReview} testid="extension-review-dialog" wide>
          <ReviewBody ext={review} />
          <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
            <button type="button" data-autofocus className={BTN} onClick={onCloseReview}>Close</button>
            {review.status === 'installed' || review.status === 'reviewed' || review.status === 'disabled'
              ? <button type="button" className={BTN} disabled={busy} onClick={() => onAct(review, 'review', {}).then(onCloseReview)} data-testid="extension-mark-reviewed">I have reviewed these</button> : null}
          </div>
        </Modal>
      ) : null}
      {confirm ? <ConfirmDialog title={confirm.title} body={confirm.body} confirmLabel={confirm.label} danger onConfirm={onConfirm} onClose={onCloseConfirm} /> : null}
    </div>
  )
}

export default function AccountExtensions() {
  const me = useStore(s => s.user?.username || s.user?.name || '')
  const mode = adminModeOf(useStore(s => s.catalogContext))
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)
  const [review, setReview] = useState(null)
  const [confirm, setConfirm] = useState(null)
  const [params, setParams] = useSearchParams()
  const tab = params.get('tab') === 'community' ? 'community' : 'installed'
  const [catalog, setCatalog] = useState(null)
  const [catalogErr, setCatalogErr] = useState('')
  const [filters, setFilters] = useState({ kind: '', tier: '', q: '' })
  const [communityReview, setCommunityReview] = useState(null)
  const loadCatalog = useCallback(() => apiFetch(`/api/community/catalog${catalogQuery(filters)}`, { keepSession: true })
    .then(r => (r.ok ? r.json() : Promise.reject(new Error(r.status === 403 ? 'Only an administrator may open this page.' : 'The catalog could not be read.'))))
    .then(b => { setCatalog(b); setCatalogErr('') }).catch(e => setCatalogErr(e.message || 'failed')), [filters])
  useEffect(() => { if (tab === 'community') loadCatalog() }, [tab, loadCatalog])
  const load = useCallback(() => apiFetch('/api/extensions', { keepSession: true })
    .then(r => (r.ok ? r.json() : Promise.reject(new Error(r.status === 403 ? 'Only an administrator may open this page.' : r.status === 503 ? 'Extensions need the database.' : 'The extensions could not be read.'))))
    .then(b => { setData(b); setErr('') }).catch(e => setErr(e.message || 'failed')), [])
  useEffect(() => { load() }, [load])
  const [scopeOptions, setScopeOptions] = useState(null)  // the departments and workspaces this admin may enable an extension for
  useEffect(() => { if (data && data.shared) accountApi.scopeOptions().then(setScopeOptions, () => setScopeOptions(null)) }, [data && data.shared])

  const act = async (ext, verb, body) => {
    setBusy(true)
    const { status, data: out } = await send('POST', `/api/extensions/${encodeURIComponent(ext.extension_id)}/${verb}`, body)
    setBusy(false)
    if (status === 200 || status === 202) setNotice({ tone: 'ok', text: status === 202 ? 'Waiting for a second administrator to approve.' : `Done: ${verb}. It is in the audit log.` })
    else setNotice({ tone: 'error', text: refusalLine(out) })
    load()
  }
  const onAct = (ext, verb, body, ask) => {
    if (!ask) return act(ext, verb, body)
    const k = verb === 'kill'
    setConfirm({ title: k ? `Stop ${ext.name} now?` : `Remove ${ext.name}?`, label: k ? 'Stop now' : 'Remove',
      body: k ? 'It is disabled everywhere at once. Nothing needs approval to stop it; lifting the stop later needs a deliberate enable.' : 'It is removed. Any data it stored is listed for you to delete or export.',
      run: () => act(ext, verb, body) })
    return Promise.resolve()
  }
  const decide = async (req, verb) => {
    setBusy(true)
    const { status, data: out } = await send('POST', `/api/extensions/requests/${encodeURIComponent(req.state_id)}/${verb}`, {})
    setBusy(false)
    setNotice(status === 200 ? { tone: 'ok', text: verb === 'approve' ? 'Approved and enabled. It is in the audit log.' : 'Rejected.' } : { tone: 'error', text: refusalLine(out) })
    load()
  }
  const check = async manifest => {
    setBusy(true)
    const { data: out } = await send('POST', '/api/extensions/validate', { manifest })
    setBusy(false)
    return out
  }
  const install = async manifest => {
    setBusy(true)
    const { status, data: out } = await send('POST', '/api/extensions/install', { manifest })
    setBusy(false)
    setNotice(status === 200 ? { tone: 'ok', text: `${out.updated ? 'Updated' : 'Installed'}. Review its permissions before enabling it.` } : { tone: 'error', text: out.problems && out.problems.length ? `The manifest is not valid: ${out.problems[0].message}` : refusalLine(out) })
    load()
  }
  const installFromCommunity = async item => {
    setBusy(true)
    const { status, data: out } = await send('POST', '/api/extensions/install', { manifest: item.manifest })
    setBusy(false)
    setCommunityReview(null)
    setNotice(status === 200 ? { tone: 'ok', text: `${out.updated ? 'Updated' : 'Installed'} ${item.title}. It is not enabled: open the Installed tab to review and enable it.` } : { tone: 'error', text: out.problems && out.problems.length ? `The manifest is not valid: ${out.problems[0].message}` : refusalLine(out) })
    load()
    loadCatalog()
  }
  return (
    <AccountGate>
      <ExtensionsView scopeOptions={scopeOptions} tab={tab} onTab={t => setParams(t === 'community' ? { tab: 'community' } : {}, { replace: true })}
        community={{ data: catalog, err: catalogErr, filters, onFilter: setFilters, onRetry: loadCatalog }}
        communityReview={communityReview} onCommunityReview={setCommunityReview} onCommunityInstall={installFromCommunity} onCloseCommunityReview={() => setCommunityReview(null)}
        data={data} err={err} notice={notice} busy={busy} me={me} mode={mode} review={review} confirm={confirm} onRetry={load} onAct={onAct}
        onReview={setReview} onDecide={decide} onCheck={check} onInstall={install} onCloseReview={() => setReview(null)}
        onConfirm={() => confirm.run()} onCloseConfirm={() => setConfirm(null)} onDismiss={() => setNotice(null)} />
    </AccountGate>
  )
}
