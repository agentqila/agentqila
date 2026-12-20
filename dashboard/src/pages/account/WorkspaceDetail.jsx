import { useEffect, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { Link, useNavigate, useParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import EmptyState from '../../components/ds/EmptyState'
import useLoad from '../../components/ds/useLoad'
import { BindingsPanel, MembersPanel, TokensPanel, day } from '../workspace/panels'
import { accountApi, r1Api, wsApi } from '../../workspaceApi'
import {
  KINDS, LIMITS_NOTE, SAVED_NOTE, TOOL_DEFAULT, budgetsFromForm, defaultText, formFromBudgets, formProblem, isDirty,
} from '../../ds/contextBudgets'
import {
  BACKGROUND_NOTE, SAVED_NOTE as POLICY_SAVED_NOTE, SWITCHES, formFromPolicy, isDirty as policyDirty, policyFromForm,
  summary as policySummary,
} from '../../ds/responsesPolicy'
import { useStore } from '../../store'
import { wsPath } from '../../shell'
import { AccountGate } from './common'
import RuntimePanel from './Runtime'
import Alert from '../../components/ds/Alert'

const TABS = [['overview', 'Overview'], ['members', 'Members'], ['catalogs', 'Catalogs'], ['tokens', 'Tokens'], ['runtime', 'Runtime']]
// C3 R3 SO9: shown in a shared install only (local mode has no quotas).
const QUOTA_TAB = ['quotas', 'Quotas']
// C3 R3 CT25: per-kind context budgets; shared install only (the proxy and the bundle read them there).
const BUDGET_TAB = ['budgets', 'Context budgets']
// C3 R4 RA12 / RA15: the Responses API policy (server-held history, provider-side storage); shared install only.
const RESPONSES_TAB = ['responses', 'Responses API']

// A quota field: empty = no quota, else a whole number >= 0.
const quotaIn = v => (v === '' || v == null ? null : Number(v))
const quotaOk = v => v === '' || v == null || /^\d{1,7}$/.test(String(v))

function Quotas({ ws }) {
  const [{ data: q, error, loading }, reload] = useLoad(() => accountApi.quotas(ws), [ws])
  const [form, setForm] = useState(null)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  useEffect(() => { if (q) setForm({ rpm: q.rpm ?? '', streams: q.streams ?? '' }) }, [q])
  if (error) return <Alert>{error}</Alert>
  if (loading || !form) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const valid = quotaOk(form.rpm) && quotaOk(form.streams)
  const save = () => {
    setErr(''); setMsg('')
    accountApi.putQuotas(ws, { rpm: quotaIn(form.rpm), streams: quotaIn(form.streams) })
      .then(() => { setMsg('Quotas saved; every proxy applies them within 2 s'); reload() })
      .catch(e => setErr(e.message))
  }
  const row = (key, label, help) => (
    <div key={key} className="grid grid-cols-[14rem_1fr] gap-4 py-2 border-b border-white/5 items-center">
      <label htmlFor={`quota-${key}`} className="text-gray-500 text-xs">{label}</label>
      <span className="flex items-center gap-2">
        <input id={`quota-${key}`} inputMode="numeric" value={form[key]} placeholder="none"
          onChange={e => setForm({ ...form, [key]: e.target.value.trim() })}
          className="w-28 bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200" />
        <span className="text-[11px] text-gray-500">{help}</span>
      </span>
    </div>
  )
  return (
    <div className="max-w-3xl text-sm" data-testid="account-ws-quotas">
      <p className="text-xs text-gray-400 mb-2">
        Over a quota the proxy answers 429 <span className="font-mono">workspace_quota</span> with Retry-After
        (the guard rule <span className="font-mono">builtin.workspace_quota</span>). Counted across every proxy
        replica; empty means no quota.
      </p>
      {row('rpm', 'Requests per minute', 'all replicas, fixed one-minute windows')}
      {row('streams', 'Concurrent streams', 'streamed replies open at once')}
      <div className="flex items-center gap-3 mt-3">
        <button type="button" disabled={!valid} onClick={save}
          className="px-3 py-1 rounded bg-cyan-500/20 text-cyan-200 text-xs disabled:opacity-40">Save</button>
        {!valid && <span className="text-xs text-red-300" role="alert">A quota is a whole number (or empty for none)</span>}
        {msg && <span className="text-xs text-emerald-300" role="status">{msg}</span>}
        {err && <span className="text-xs text-red-300" role="alert">{err}</span>}
      </div>
      {q && q.updated_at && <p className="mt-2 text-[11px] text-gray-500">Changed {day(q.updated_at)}{q.updated_by ? ` by ${q.updated_by}` : ''}</p>}
    </div>
  )
}

const BUDGET_INPUT = 'w-28 bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200'

// How many tokens one item may keep before a lossy pass may fold it, per tool and per kind. Empty = the default,
// "off" = no budget. Workspace admins change it (the API says 403 to anyone else); it reaches every proxy within 2 s
// and an embedded app with its next policy bundle.
function ContextBudgets({ ws }) {
  const [{ data: d, error, loading }, reload] = useLoad(() => wsApi.contextBudgets(ws), [ws])
  const [form, setForm] = useState(null)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  useEffect(() => { if (d) setForm(formFromBudgets(d.budgets)) }, [d])
  if (error) return <Alert>{error}</Alert>
  if (loading || !form) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const problem = formProblem(form)
  const dirty = isDirty(d.budgets, form)
  const edit = patch => { setMsg(''); setForm({ ...form, ...patch }) }
  const setTool = (i, patch) => edit({ tools: form.tools.map((t, j) => (j === i ? { ...t, ...patch } : t)) })
  const save = () => {
    setErr(''); setMsg('')
    wsApi.putContextBudgets(ws, budgetsFromForm(form))
      .then(() => { setMsg(SAVED_NOTE); reload() })
      .catch(e => setErr(e.message))
  }
  const field = (id, label, help, value, onChange, def) => (
    <div key={id} className="grid grid-cols-[14rem_1fr] gap-4 py-2 border-b border-white/5 items-center">
      <label htmlFor={id} className="text-gray-500 text-xs">{label}</label>
      <span className="flex items-center gap-2">
        <input id={id} value={value} placeholder={defaultText(def)} onChange={e => onChange(e.target.value.trim())} className={BUDGET_INPUT} />
        <span className="text-[11px] text-gray-500">{help}</span>
      </span>
    </div>
  )
  return (
    <div className="max-w-3xl text-sm" data-testid="account-ws-budgets">
      <p className="text-xs text-gray-400 mb-2 flex items-center gap-2">
        Items over budget are folded to fit.
        <InfoTip label="About context budgets">A tool output, file, document or table over its budget is folded to fit; one under it is never changed, and a
        folded item says what was folded and how to get it back. {LIMITS_NOTE}</InfoTip>
      </p>
      <h3 className="text-xs font-semibold text-gray-300 mt-3">Tool output</h3>
      {field('budget-tool', 'Every tool', 'tokens per tool result', form.tool, v => edit({ tool: v }), TOOL_DEFAULT)}
      {form.tools.map((t, i) => (
        <div key={i} className="grid grid-cols-[14rem_1fr] gap-4 py-2 border-b border-white/5 items-center">
          <input aria-label={`Tool name ${i + 1}`} value={t.name} placeholder="tool name, e.g. Bash" maxLength={128}
            onChange={e => setTool(i, { name: e.target.value })} className="bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono" />
          <span className="flex items-center gap-2">
            <input aria-label={`Budget for ${t.name || 'tool'}`} value={t.value} placeholder="tokens or off"
              onChange={e => setTool(i, { value: e.target.value.trim() })} className={BUDGET_INPUT} />
            <button type="button" className="text-[11px] font-mono text-red-300 hover:text-red-200"
              onClick={() => edit({ tools: form.tools.filter((_, j) => j !== i) })}>Remove</button>
          </span>
        </div>
      ))}
      <button type="button" className="mt-2 text-[11px] font-mono text-cyan-300 hover:text-cyan-200"
        onClick={() => edit({ tools: [...form.tools, { name: '', value: '' }] })}>+ Add a tool</button>
      <h3 className="text-xs font-semibold text-gray-300 mt-4">By kind of content</h3>
      {KINDS.map(k => field(`budget-${k.key}`, k.label, k.line, form[k.key], v => edit({ [k.key]: v }), k.def))}
      <div className="flex items-center gap-3 mt-3">
        <button type="button" disabled={!dirty || !!problem} onClick={save}
          className="px-3 py-1 rounded bg-cyan-500/20 text-cyan-200 text-xs disabled:opacity-40">Save</button>
        {problem && <span className="text-xs text-red-300" role="alert">{problem}</span>}
        {msg && <span className="text-xs text-emerald-300" role="status">{msg}</span>}
        {err && <span className="text-xs text-red-300" role="alert">{err}</span>}
      </div>
      {d.updated_at && <p className="mt-2 text-[11px] text-gray-500">Changed {day(d.updated_at)}{d.updated_by ? ` by ${d.updated_by}` : ''}</p>}
    </div>
  )
}

// Two switches a workspace admin sets (the API says 403 to anyone else). Both default to off; a change reaches every
// proxy within 2 s and an embedded app with its next policy bundle.
function ResponsesApi({ ws }) {
  const [{ data: d, error, loading }, reload] = useLoad(() => wsApi.responsesPolicy(ws), [ws])
  const [form, setForm] = useState(null)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  useEffect(() => { if (d) setForm(formFromPolicy(d.policy)) }, [d])
  if (error) return <Alert>{error}</Alert>
  if (loading || !form) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const dirty = policyDirty(d.policy, form)
  const save = () => {
    setErr(''); setMsg('')
    wsApi.putResponsesPolicy(ws, policyFromForm(form))
      .then(() => { setMsg(POLICY_SAVED_NOTE); reload() })
      .catch(e => setErr(e.message))
  }
  return (
    <div className="max-w-3xl text-sm" data-testid="account-ws-responses">
      <p className="text-xs text-gray-400 mb-2">
        Applies to the OpenAI Responses API (<span className="font-mono">/v1/responses</span>) through the proxy and in
        embedded apps. {BACKGROUND_NOTE}
      </p>
      {SWITCHES.map(s => (
        <div key={s.key} className="py-3 border-b border-white/5">
          <label className="flex items-center gap-2 text-xs text-gray-200">
            <input type="checkbox" role="switch" aria-label={s.label} checked={!!form[s.key]}
              onChange={e => { setMsg(''); setForm({ ...form, [s.key]: e.target.checked }) }} />
            {s.label}
          </label>
          <p className="text-[11px] text-gray-500 mt-1 ml-6">{s.line}</p>
        </div>
      ))}
      <p className="mt-3 text-[11px] text-gray-400">Now: {policySummary(d.policy)}</p>
      <div className="flex items-center gap-3 mt-3">
        <button type="button" disabled={!dirty} onClick={save}
          className="px-3 py-1 rounded bg-cyan-500/20 text-cyan-200 text-xs disabled:opacity-40">Save</button>
        {msg && <span className="text-xs text-emerald-300" role="status">{msg}</span>}
        {err && <span className="text-xs text-red-300" role="alert">{err}</span>}
      </div>
      {d.updated_at && <p className="mt-2 text-[11px] text-gray-500">Changed {day(d.updated_at)}{d.updated_by ? ` by ${d.updated_by}` : ''}</p>}
    </div>
  )
}

function Overview({ w, nodes, onChanged }) {
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const rw = new Set((w.bindings || []).filter(b => b.access === 'read_write').map(b => b.catalog))
  const schemas = (nodes || []).filter(n => n.kind === 'namespace' && rw.has(n.parent))
  const name = id => (nodes || []).find(n => n.id === id)?.name || id
  const change = v => {
    setErr('')
    accountApi.updateWorkspace(w.id, { runs_schema_id: v || null }).then(() => { setMsg('Runs schema changed'); onChanged() })
      .catch(e => setErr(e.message))
  }
  return (
    <dl className="max-w-3xl text-sm" data-testid="account-ws-overview">
      {[['Id', <span className="font-mono text-xs">{w.id}</span>],
        ['Description', w.description || <span className="text-gray-600">—</span>],
        ['Department', w.department_name ? <Link className="text-cyan-300" to="/account/departments" data-testid="ws-department">{w.department_name}</Link> : <span className="text-gray-600">—</span>],
        ['Runs land in', (
          <span className="flex items-center gap-2">
            <select aria-label="Runs schema" value={w.runs_schema_id || ''} onChange={e => change(e.target.value)}
              className="bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200">
              <option value="">not set</option>
              {w.runs_schema_id && !schemas.some(s => s.id === w.runs_schema_id) && <option value={w.runs_schema_id}>{w.runs_schema_id}</option>}
              {schemas.map(s => <option key={s.id} value={s.id}>{name(s.parent)} › {s.name}</option>)}
            </select>
            {msg && <span className="text-xs text-emerald-300" role="status">{msg}</span>}
            {err && <span className="text-xs text-red-300" role="alert">{err}</span>}
          </span>)],
        ['Created', `${day(w.created_at)}${w.created_by ? ` by ${w.created_by}` : ''}`],
        ['Bound catalogs', (w.bindings || []).length],
      ].map(([k, v]) => (
        <div key={k} className="grid grid-cols-[10rem_1fr] gap-4 py-2 border-b border-white/5">
          <dt className="text-gray-500 text-xs pt-0.5">{k}</dt><dd className="text-gray-200">{v}</dd>
        </div>
      ))}
    </dl>
  )
}

function Detail() {
  const { ws, tab } = useParams()
  const navigate = useNavigate()
  const setCrumbName = useStore(s => s.setCrumbName)
  const reloadWorkspaces = useStore(s => s.reloadWorkspaces)
  const shared = useStore(s => s.catalogContext && s.catalogContext.mode === 'shared')
  const [{ data: w, error, loading }, reload] = useLoad(() => accountApi.workspace(ws), [ws])
  const [{ data: nodes }] = useLoad(() => r1Api.tree(), [])
  const [{ data: principals }] = useLoad(() => accountApi.principals(), [])
  const [editing, setEditing] = useState(false)
  const [archiving, setArchiving] = useState(false)
  useEffect(() => { setCrumbName(w && w.name); return () => setCrumbName(null) }, [w && w.name])
  if (error) return <EmptyState title="Workspace not found" body={error} action={{ label: 'All workspaces', to: '/account/workspaces' }} />
  if (loading && !w) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!w) return null
  const changed = () => { reload(); reloadWorkspaces() }
  const archived = w.status === 'archived'
  const tabs = (shared ? [...TABS, QUOTA_TAB, BUDGET_TAB, RESPONSES_TAB] : TABS).map(([id, label]) => ({ id, label, render: () => {
    if (id === 'quotas') return <Quotas ws={ws} />
    if (id === 'budgets') return <ContextBudgets ws={ws} />
    if (id === 'responses') return <ResponsesApi ws={ws} />
    if (id === 'members') return <MembersPanel ws={ws} canManage principals={principals || []} canDelete
      workspace={{ id: w.id, name: w.name, status: w.status }} onDeleted={() => { reloadWorkspaces(); navigate('/account/workspaces') }} />
    if (id === 'catalogs') return <BindingsPanel ws={ws} bindings={w.bindings} runsSchemaId={w.runs_schema_id} nodes={nodes} canEdit onChanged={changed} />
    if (id === 'tokens') return <TokensPanel ws={ws} summary={w} all />
    if (id === 'runtime') return <RuntimePanel ws={ws} />
    return <Overview w={w} nodes={nodes} onChanged={changed} />
  } }))
  return (
    <>
      <DetailPage testid="account-workspace" title={w.name} subtitle={w.department_name ? `${w.id} · ${w.department_name}` : w.id} badges={[{ status: w.status || 'active' }]}
        tabs={tabs} tab={tab || 'overview'} tabTo={id => `/account/workspaces/${ws}/${id}`}
        actions={[
          { label: 'Edit', onClick: () => setEditing(true) },
          { label: archived ? 'Restore' : 'Archive', danger: !archived, disabled: ws === 'ws_default' && !archived, onClick: () => setArchiving(true) },
        ]} />
      <p className="mt-4 text-[11px] text-gray-500">
        <Link className="text-cyan-300" to={wsPath(ws, '/')}>Open the workspace</Link>
        <span className="mx-2 text-gray-600" aria-hidden="true">·</span>
        <Link className="text-cyan-300" to={wsPath(ws, '/settings')} data-testid="open-workspace-settings">Open its workspace settings</Link>
      </p>
      {editing && (
        <CreateDialog title="Edit workspace" submitLabel="Save" values={{ name: w.name, description: w.description || '' }}
          fields={[{ name: 'name', label: 'Name', type: 'text', required: true }, { name: 'description', label: 'Description', type: 'textarea' }]}
          onSubmit={v => accountApi.updateWorkspace(ws, { name: v.name.trim(), description: (v.description || '').trim() })}
          onClose={out => { setEditing(false); if (out) changed() }} />
      )}
      {archiving && (
        <ConfirmDialog title={archived ? 'Restore workspace' : 'Archive workspace'} danger={!archived}
          confirmLabel={archived ? 'Restore' : 'Archive'}
          body={archived ? <>Restore <b>{w.name}</b>? Its members and tokens work again.</>
            : <>Archive <b>{w.name}</b>? Its tokens stop working on every proxy and members lose access until it is restored.</>}
          onConfirm={() => accountApi.updateWorkspace(ws, { status: archived ? 'active' : 'archived' })}
          onClose={out => { setArchiving(false); if (out) changed() }} />
      )}
    </>
  )
}

export default function WorkspaceDetail() {
  return <AccountGate><Detail /></AccountGate>
}
