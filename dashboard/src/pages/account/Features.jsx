import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import { forbiddenWords } from '../../ds/errorWords'
import { useStore } from '../../store'
import { Pill } from '../../components/ds/Wf'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import EmptyState from '../../components/ds/EmptyState'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import InstanceSettingEditor from '../settings/InstanceSettingEditor'
import { AccountGate, PageHeader } from './common'
import { appliesLine, changeLine, effectLine, groupFeatures, stateOf } from '../../ds/features'
import { SCOPE_LABELS, canSwitch, chipOf, overrideCount, overrideLabel, overrideLines, overrideOptions, overridableChip, setAtText, sourceLine, staleCount, desiredOf, featurePage, lockedWhy, outcomeOf, pillarGroups, planView, requestActions, requestLine, scopeChoices, scopeQuery } from '../../ds/featuresControl'
import { adminModeOf } from '../../ds/adminLayout'
import { NAV_PAGES } from '../../ds/navLayout'

// Admin console > Features (Platform settings): every optional feature of the Feature Map with a switch, per scope (this install,
// an organization, a workspace; a lower level can only narrow). The Rust core decides everything (cc-policy::feature_control): what
// else turns on or stops, what blocks a switch, whether it is risky and needs a second approver, what "why disabled" says. This page
// renders `/api/features/control`, previews every change in a dialog, and sends the confirmed one (audit first). Below it, the older
// switchboard keeps the settings behind each feature and the switches other pages own.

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

/** The on/off switch: a real button with role=switch, named by the feature, with the reason it cannot be used as text. */
export function Switch({ checked, disabled, label, onClick, describedBy, testid }) {
  return (
    <button type="button" role="switch" aria-checked={checked} aria-label={label} aria-describedby={describedBy} disabled={disabled} onClick={onClick}
      data-testid={testid} className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${checked ? 'bg-emerald-500/40 border-emerald-400/60' : 'bg-white/5 border-white/20'}`}>
      <span aria-hidden="true" className={`inline-block h-3.5 w-3.5 rounded-full bg-white transition-transform ${checked ? 'translate-x-4' : 'translate-x-0.5'}`} />
    </button>
  )
}

/** One feature of the map: name, state chip, switch, kill, the on/off/cost sentences, the "why disabled" words. */
export function SwitchRow({ row, scope, busy, onToggle, onKill, options = [], onOverride = () => {}, onClearStale = () => {} }) {
  const chip = chipOf(row)
  const why = lockedWhy(row, scope)
  const st = row.state || {}
  const c = row.control || {}
  const cat = row.catalog || {}
  const descId = `feature-why-${row.id}`
  const checked = !!st.enabled
  const showWhy = !st.enabled && row.why && c.kind !== 'fixed'
  const pageLink = st.enabled && c.kind !== 'fixed' ? featurePage(row) : null   // a switchable feature that owns a page of the sidebar links to it
  const canKill = st.enabled && c.kill && scope === 'instance' && (c.kind === 'registry' || c.kind === 'narrow')
  return (
    <li className="glass-card p-3 space-y-1.5 flex flex-col h-32" data-testid={`feature-row-${row.id}`}>
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white flex items-center gap-2 flex-wrap">
          {row.name}
          <Pill tone={chip.tone}>{chip.text}</Pill>
          {row.risky ? <Pill tone="warn" title="Spends money or changes who may do what: turning it on asks for care, and for a second approver on a shared install.">Risky</Pill> : null}
          {c.locked ? <Pill tone="warn" title={why}>Locked by environment</Pill> : null}
          {row.pending ? <Pill tone="info">Request waiting</Pill> : null}
          <Pill tone="plain" title={row.set_at === 'install' ? 'Only the install switches this feature; nothing below it can.' : 'The organization owns this switch; lower levels can only narrow it, and only where the organization allows.'}>{setAtText(row)}</Pill>
          {overridableChip(row, options) ? <Pill tone="info" title="The organization lets these levels narrow this feature for themselves.">{overridableChip(row, options)}</Pill> : null}
          {scope === 'org' && overrideCount(row) ? <Pill tone="plain" title="Active department and workspace overrides of this feature.">{overrideCount(row)} override{overrideCount(row) === 1 ? '' : 's'}</Pill> : null}
        </h3>
        <div className="flex items-center gap-2">
          {canKill
            ? <button type="button" className={BTN} disabled={busy || !!why} onClick={() => onKill(row)} data-testid={`feature-kill-${row.id}`}>Kill switch</button> : null}
          <Switch checked={checked} disabled={busy || !canSwitch(row, scope)} label={`${row.name}: ${checked ? 'on' : 'off'}`} describedBy={why || showWhy ? descId : undefined}
            onClick={() => onToggle(row, desiredOf(row))} testid={`feature-switch-${row.id}`} />
        </div>
      </div>
      {cat.on || overrideCount(row) || scope === 'org' ? (
        <div className="flex items-center gap-2 flex-wrap text-xs">
          {cat.on || overrideCount(row) ? (
            <details className="text-xs text-gray-300 relative" data-testid={`feature-details-${row.id}`}>
              <summary className="cursor-pointer text-gray-400 hover:text-gray-200">What it does and costs</summary>
              <dl className="grid grid-cols-[3rem_1fr] gap-x-3 gap-y-1 p-3 absolute z-20 left-0 w-72 top-full mt-1 rounded-lg border border-white/15 bg-[#0b1119] shadow-xl">
                {cat.on ? <><dt className="text-gray-500">On</dt><dd>{cat.on}</dd>
                <dt className="text-gray-500">Off</dt><dd>{cat.off}</dd>
                <dt className="text-gray-500">Cost</dt><dd>{cat.cost}</dd></> : null}
                {overrideCount(row) ? <><dt className="text-gray-500">Overrides</dt>
                  <dd><ul className="space-y-0.5" data-testid={`feature-overrides-${row.id}`}>{overrideLines(row).map((t, i) => <li key={i}>{t}</li>)}</ul></dd></> : null}
              </dl>
            </details>
          ) : null}
          {scope === 'org' && row.set_at !== 'install' && (c.kind === 'registry' || c.kind === 'narrow') && options.length ? (
            <label className="flex items-center gap-1 text-gray-400">
              <span>Allow overrides</span>
              <select className={SELECT} value={row.override_at || 'none'} disabled={busy} onChange={e => onOverride(row, e.target.value)} aria-label={`${row.name}: allow overrides`}
                data-testid={`feature-override-${row.id}`} title={row.suggested_override && row.suggested_override !== 'none' ? `Suggested: ${overrideLabel(options, row.suggested_override)}` : undefined}>
                {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
              </select>
            </label>
          ) : null}
        </div>
      ) : null}
      {row.requires && row.requires.length ? <p className="text-xs text-gray-500">Needs: {row.requires.map(r => r.replace(/_/g, ' ')).join(', ')}</p> : null}
      <p id={descId} className={`text-xs text-amber-200/80 empty:hidden mt-auto pt-1 line-clamp-2`} title={showWhy || why ? `${showWhy ? row.why : ''} ${why || ''}`.trim() : undefined} data-testid={`feature-why-text-${row.id}`}>
        {scope === 'org' && staleCount(row) ? <>{staleCount(row)} override{staleCount(row) === 1 ? '' : 's'} no longer apply. <button type="button" className="underline text-cyan-300 hover:text-cyan-200" disabled={busy} onClick={() => onClearStale(row)} data-testid={`feature-clear-${row.id}`}>Clear them</button>{' '}</> : null}
        {sourceLine(row, scope) ? <>{sourceLine(row, scope)}{' '}</> : null}
        {showWhy ? row.why : ''}{showWhy && why ? ' ' : ''}{why}
        {c.owner_link ? <> <Link to={c.owner_link} className="text-cyan-300 hover:text-cyan-200" data-testid="feature-owner-link">Open its page</Link></> : null}
        {pageLink ? <> <Link to={pageLink.to} className="text-cyan-300 hover:text-cyan-200" data-testid="feature-page-link">Open {pageLink.label}</Link></> : null}
      </p>
    </li>
  )
}

const PLAN_LABEL = { blocks: 'It cannot be switched', enables: 'Also turns on', stops: 'Will stop working', risky: 'Before you turn it on' }
const PLAN_TONE = { blocks: 'text-red-200', enables: 'text-sky-200', stops: 'text-amber-200', risky: 'text-amber-200' }

/** The dependency preview: what else turns on or stops, what blocks, what it costs. Confirm sends the change. */
export function PlanDialog({ plan, shared, onConfirm, onClose }) {
  const v = planView(plan, { shared })
  const list = key => (v.lines[key].length
    ? (
      <div data-testid={`plan-${key}`}>
        <p className={`text-xs font-semibold ${PLAN_TONE[key]}`}>{PLAN_LABEL[key]}</p>
        <ul className="list-disc pl-5 text-xs text-gray-300 space-y-0.5">{v.lines[key].map((t, i) => <li key={i}>{t}</li>)}</ul>
      </div>
    ) : null)
  if (v.mode === 'noop') {
    return <ConfirmDialog title={v.title} body={<p data-testid="plan-noop">Nothing to change: it is already in that state.</p>} confirmLabel="Close" onConfirm={async () => null} onClose={onClose} />
  }
  const nothing = !v.lines.blocks.length && !v.lines.enables.length && !v.lines.stops.length && !v.lines.risky.length
  return (
    <ConfirmDialog title={v.title} danger={v.danger} confirmLabel={v.confirmLabel} confirmDisabled={v.mode === 'blocked'} onConfirm={onConfirm} onClose={onClose}
      body={(
        <div className="space-y-3" data-testid="plan-dialog" data-mode={v.mode}>
          {v.lines.effect ? <p className="text-xs text-gray-300" data-testid="plan-effect">{v.lines.effect}</p> : null}
          {list('blocks')}
          {list('enables')}
          {list('stops')}
          {list('risky')}
          {v.mode === 'request' ? <p className="text-xs text-sky-200" data-testid="plan-approval">This is a risky switch on a shared install: it waits until a different administrator approves it. Nothing changes before then.</p> : null}
          {nothing ? <p className="text-xs text-gray-400">Nothing else is affected.</p> : null}
        </div>
      )} />
  )
}

/** Requests waiting for a second approver, and the recent ones. */
export function RequestsPanel({ requests, names, me, soloOptin, busy, onDecide, options = [] }) {
  const rows = (requests || []).slice(0, 8)
  if (!rows.length) return null
  return (
    <section className="space-y-2" aria-label="Switch requests" data-testid="feature-requests">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Requests</h2>
      <ul className="space-y-1">
        {rows.map(r => (
          <li key={r.request_id} className="flex items-center justify-between gap-3 flex-wrap text-xs text-gray-300 glass-card px-3 py-2" data-testid={`feature-request-${r.request_id}`}>
            <span>
              {requestLine(r, names, options)} <Pill tone={r.state === 'pending' ? 'info' : r.state === 'applied' ? 'ok' : 'plain'}>{r.state}</Pill>
              {r.approval_code === 'solo_override' ? <Pill tone="warn" title="Approved by the only administrator, by the audited opt-in.">Self-approved</Pill> : null}
            </span>
            <span className="flex gap-2">
              {requestActions(r, me, soloOptin).map(a => (
                <button key={a} type="button" className={BTN} disabled={busy} onClick={() => onDecide(r, a)} data-testid={`feature-request-${a}`}>
                  {{ approve: 'Approve', reject: 'Reject', cancel: 'Cancel request' }[a]}
                </button>
              ))}
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}

// Account > Features rows (the older switchboard): the Rust catalog says what each does and
// costs; editable ones are the instance settings (audited first, env var locks), the rest link to the page that owns the switch.
export function FeatureRow({ row, onSaved }) {
  const st = stateOf(row)
  const now = effectLine(row)
  return (
    <li className="glass-card p-3 space-y-1.5 flex flex-col" data-testid={`feature-${row.id}`}>
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white flex items-center gap-2">{row.title}
          <Pill tone={st.tone}>{st.text}</Pill>
          {row.locked ? <Pill tone="warn" title={row.env_note}>Locked by environment</Pill> : null}
          {row.editable && row.applies === 'restart' ? <Pill tone="info">Needs a restart</Pill> : null}
        </h3>
        <span className="cc-text-label text-gray-500" data-testid="feature-change">{changeLine(row)}</span>
      </div>
      <dl className="grid grid-cols-[4.5rem_1fr] gap-x-3 gap-y-1 text-xs text-gray-300">
        <dt className="text-gray-500">On</dt><dd>{row.on}</dd>
        <dt className="text-gray-500">Off</dt><dd>{row.off}</dd>
        <dt className="text-gray-500">Cost</dt><dd>{row.cost}</dd>
      </dl>
      {now && row.available !== false ? <p className="text-xs text-gray-400">Now: {now}</p> : null}
      {row.detail ? <p className="text-xs text-gray-500">{row.detail}</p> : null}
      {row.env_note && (row.locked || row.env_set || row.env_role !== 'lock')
        ? <p className="text-xs text-amber-200/80" data-testid="feature-env-note">{row.env_note}</p> : null}
      {row.editable ? (
        <div className="space-y-1">
          <InstanceSettingEditor item={row.setting} onSaved={onSaved} />
          <p className="cc-text-label text-gray-500">{appliesLine(row)}</p>
        </div>
      ) : row.available === false ? null : (
        <p className="text-xs"><Link to={row.link} className="text-cyan-300 hover:text-cyan-200" data-testid="feature-link">Change it on its own page</Link></p>
      )}
    </li>
  )
}

/** The older switchboard: the settings behind each feature and the switches other pages own. */
function SettingsBehind() {
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const load = useCallback(() => apiFetch('/api/switchboard', { keepSession: true })
    .then(async r => (r.ok ? r.json() : Promise.reject(new Error(r.status === 403
      ? forbiddenWords(((await r.json().catch(() => ({}))) || {}).error, 'Only an administrator may open this page.')
      : 'The switchboard could not be read.'))))
    .then(b => { setData(b); setErr('') }).catch(e => setErr(e.message || 'failed')), [])
  useEffect(() => { load() }, [load])
  return (
    <details className="space-y-3" data-testid="feature-settings-behind">
      <summary className="text-xs font-bold uppercase tracking-wide text-gray-400 cursor-pointer">Settings behind the features, and switches other pages own</summary>
      {err ? <Alert>{err}</Alert> : null}
      {!data && !err ? <p className="text-xs text-gray-500">Loading...</p> : null}
      {groupFeatures(data && data.features).map(g => (
        <section key={g.name} className="space-y-2" aria-label={g.name}>
          <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">{g.name}</h2>
          <ul className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4 gap-2">{g.rows.map(r => <FeatureRow key={r.id} row={r} onSaved={load} />)}</ul>
        </section>
      ))}
    </details>
  )
}

/** The page body, from plain props (the tests render it for each state). */
export function FeaturesView({ data, err, scope, setScope, workspace, setWorkspace, workspaces, department = '', setDepartment = () => {}, departments = [], level = '', setLevel = () => {}, onOverride = () => {}, onClearStale = () => {}, dialog, notice, busy, me, mode, onRetry, onToggle, onKill, onDecide, onConfirm, onCloseDialog, onDismiss }) {
  const shared = !!(data && data.shared)
  const groups = pillarGroups(data, level)
  const options = overrideOptions(data)
  const names = Object.fromEntries(((data && data.rows) || []).map(r => [r.id, r.name]))
  return (
      <div className="space-y-4" data-testid="account-features">
        <PageHeader title="Features" />
        <p className="text-xs text-gray-400">Every capability that can be turned on or off. Each change is written to the audit log first; a setting an environment variable controls is locked here and says so.</p>
        <p className="text-xs text-gray-500">
          Switch a feature on or off for the whole install{shared ? ' or for an organization. A department or workspace can narrow a feature only where the organization allowed overriding it' : ''}. You see what else turns on or stops before you confirm.{' '}
          <Link to={mode === 'plain' ? '/admin/audit' : '/account/audit'} className="text-cyan-300 hover:text-cyan-200" data-testid="feature-audit-link">Open the audit trail</Link>.
        </p>
        {data && options.length ? (
          <div className="flex items-center gap-3 flex-wrap" data-testid="feature-level">
            <label className="text-xs text-gray-300" htmlFor="feature-level-select">Overridable</label>
            <select id="feature-level-select" className={SELECT} value={level} onChange={e => setLevel(e.target.value)} data-testid="feature-level-select">
              <option value="">All</option>
              {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </div>
        ) : null}
        {shared ? (
          <div className="flex items-center gap-3 flex-wrap" data-testid="feature-scope">
            <label className="text-xs text-gray-300" htmlFor="feature-scope-select">Switch for</label>
            <select id="feature-scope-select" className={SELECT} value={scope} onChange={e => setScope(e.target.value)} data-testid="feature-scope-select">
              {scopeChoices(data).map(s => <option key={s} value={s}>{SCOPE_LABELS[s]}</option>)}
            </select>
            {scope === 'department' ? (
              <select aria-label="Department" className={SELECT} value={department} onChange={e => setDepartment(e.target.value)} data-testid="feature-department-select">
                <option value="">choose a department</option>
                {departments.map(d => <option key={d.id} value={d.id}>{d.name}</option>)}
              </select>
            ) : null}
            {scope === 'workspace' ? (
              <select aria-label="Workspace" className={SELECT} value={workspace} onChange={e => setWorkspace(e.target.value)} data-testid="feature-workspace-select">
                <option value="">choose a workspace</option>
                {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
              </select>
            ) : null}
          </div>
        ) : null}
        {notice ? <Alert tone={notice.tone} testid="feature-notice" onDismiss={onDismiss}>{notice.text}</Alert> : null}
        {err ? <Alert tone="error" title="Could not load the features" testid="feature-error" action={<button type="button" className={BTN} onClick={onRetry} data-testid="feature-retry">Retry</button>}>{err}</Alert> : null}
        {!data && !err ? <div data-testid="feature-loading" aria-busy="true"><LoadingSkeleton rows={5} /></div> : null}
        {data && !groups.length ? <EmptyState title="No features to show" body="The feature map is empty on this install." testid="feature-empty" /> : null}
        {data && scope === 'department' && !department ? <p className="text-xs text-gray-400" data-testid="feature-pick-department">Choose a department to switch features for it and its workspaces.</p> : null}
        {data && scope === 'workspace' && !workspace ? <p className="text-xs text-gray-400" data-testid="feature-pick-workspace">Choose a workspace to switch features for it.</p> : null}
        {data ? <RequestsPanel requests={data.requests} names={names} me={me} soloOptin={data.solo_optin} busy={busy} onDecide={onDecide} options={options} /> : null}
        {groups.map(g => (
          <section key={g.name} className="space-y-2" aria-label={g.name} data-testid={`feature-pillar-${g.name}`}>
            <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">{g.name}</h2>
            <ul className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4 gap-2">
              {g.rows.map(r => <SwitchRow key={r.id} row={r} scope={scope} busy={busy || (scope === 'workspace' && !workspace) || (scope === 'department' && !department)} onToggle={onToggle} onKill={onKill} options={options} onOverride={onOverride} onClearStale={onClearStale} />)}
            </ul>
          </section>
        ))}
        {dialog ? <PlanDialog plan={dialog.plan} shared={shared} onConfirm={onConfirm} onClose={onCloseDialog} /> : null}
        <SettingsBehind />
      </div>
  )
}

export default function AccountFeatures() {
  const me = useStore(s => s.user?.username || s.user?.name || '')
  const mode = adminModeOf(useStore(s => s.catalogContext))
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [scope, setScope] = useState('instance')
  const [workspace, setWorkspace] = useState('')
  const [workspaces, setWorkspaces] = useState([])
  const [department, setDepartment] = useState('')
  const [departments, setDepartments] = useState([])
  const [level, setLevel] = useState('')
  const [overrideDlg, setOverrideDlg] = useState(null)
  const [dialog, setDialog] = useState(null)
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)
  const body = useCallback(row => ({ id: row.id, scope, ...(scope === 'workspace' ? { workspace_id: workspace } : {}), ...(scope === 'department' ? { department_id: department } : {}) }), [scope, workspace, department])
  const load = useCallback(() => apiFetch('/api/features/control' + scopeQuery(scope, '', workspace, department), { keepSession: true })
    .then(r => (r.ok ? r.json() : Promise.reject(new Error(r.status === 403 ? 'Only an administrator may open this page.' : 'The features could not be read.'))))
    .then(b => { setData(b); setErr('') }).catch(e => setErr(e.message || 'failed')), [scope, workspace, department])
  useEffect(() => { setData(null); load() }, [load])
  const shared = !!(data && data.shared)
  useEffect(() => {
    if (!shared) return
    apiFetch('/api/account/workspaces', { keepSession: true }).then(r => (r.ok ? r.json() : null)).then(d => {
      const list = (d && (Array.isArray(d) ? d : d.workspaces)) || []
      setWorkspaces(list.map(w => ({ id: w.workspace_id || w.id, name: w.name || w.workspace_id || w.id })))
    }).catch(() => {})
    apiFetch('/api/account/departments', { keepSession: true }).then(r => (r.ok ? r.json() : null)).then(d => {
      const list = (d && (Array.isArray(d) ? d : d.departments)) || []
      setDepartments(list.map(x => ({ id: x.department_id || x.id, name: x.name || x.department_id || x.id })))
    }).catch(() => {})
  }, [shared])

  const preview = async (row, desired, kill = false) => {
    setNotice(null)
    setBusy(true)
    const { status, data: plan } = await send('POST', '/api/features/plan', { ...body(row), desired, kill })
    setBusy(false)
    if (status !== 200) { setNotice({ tone: 'error', text: plan.error ? String(plan.error).replace(/_/g, ' ') : `The preview failed (HTTP ${status}).` }); return }
    setDialog({ row, plan, desired, kill })
  }
  const confirm = async () => {
    const { row, desired, kill } = dialog
    const { status, data: out } = await send('POST', '/api/features/switch', { ...body(row), desired, kill, confirm: true })
    const o = outcomeOf(status, out)
    if (o.tone === 'error') throw new Error(o.text)
    setNotice(o)
    load()
    return out
  }
  const overrideBody = (row, value) => ({ id: row.id, override_at: value })
  const confirmOverride = async () => {
    const { row, value } = overrideDlg
    const { status, data: out } = await send('POST', '/api/features/override', { ...overrideBody(row, value), confirm: true })
    const o = outcomeOf(status, out)
    if (o.tone === 'error') throw new Error(o.text)
    setNotice(o)
    load()
    return out
  }
  const clearStale = async row => {
    setBusy(true)
    const { status, data: out } = await send('POST', '/api/features/overrides/clear', { id: row.id, confirm: true })
    setBusy(false)
    setNotice(outcomeOf(status, out))
    load()
  }
  const decide = async (req, verb) => {
    setBusy(true)
    const { status, data: out } = await send('POST', `/api/features/requests/${encodeURIComponent(req.request_id)}/${verb}`, verb === 'approve' ? undefined : {})
    setBusy(false)
    const done = { approve: 'Approved and applied. The change is in the audit log.', reject: 'Rejected.', cancel: 'Request cancelled.' }[verb]
    setNotice(status === 200 ? { tone: 'ok', text: done } : outcomeOf(status, out))
    load()
  }
  return (
    <AccountGate>
      <FeaturesView data={data} err={err} scope={scope} setScope={setScope} workspace={workspace} setWorkspace={setWorkspace} workspaces={workspaces} department={department} setDepartment={setDepartment} departments={departments} level={level} setLevel={setLevel}
        onOverride={(row, value) => setOverrideDlg({ row, value })} onClearStale={clearStale}
        dialog={dialog} notice={notice} busy={busy} me={me} mode={mode} onRetry={load} onToggle={(row, d) => preview(row, d)} onKill={row => preview(row, 'off', true)}
        onDecide={decide} onConfirm={confirm} onCloseDialog={() => setDialog(null)} onDismiss={() => setNotice(null)} />
      {overrideDlg ? (
        <ConfirmDialog title={`Allow overrides for ${overrideDlg.row.name}: ${overrideLabel(overrideOptions(data), overrideDlg.value)}?`} confirmLabel={overrideDlg.row.risky && shared ? 'Send for approval' : 'Save'}
          onConfirm={confirmOverride} onClose={() => setOverrideDlg(null)}
          body={<p className="text-xs text-gray-300" data-testid="override-dialog">{overrideDlg.value === 'none'
            ? 'Departments and workspaces will no longer be able to switch this feature for themselves. Their existing overrides are kept but stop applying until you allow overrides again.'
            : 'Departments (and workspaces, when chosen) may switch this feature OFF for themselves. They can never turn on what the organization or install has off.'}
            {overrideDlg.row.risky && shared ? ' This feature is risky, so the change waits for a second administrator.' : ''}</p>} />
      ) : null}
    </AccountGate>
  )
}
