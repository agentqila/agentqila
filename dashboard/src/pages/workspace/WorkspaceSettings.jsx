import { Link, useParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import StatusBadge from '../../components/ds/StatusBadge'
import CopyField from '../../components/ds/CopyField'
import { useStore } from '../../store'
import { wsPath } from '../../shell'
import { BindingsPanel, MembersPanel, TokensPanel } from './panels'
import SourcesPanel from '../../components/ds/SourcesPanel'
import { ReadinessSettings } from '../../components/ds/Readiness'
import { ProtectionSettings } from '../../components/ds/ProtectionSettings'
import EvaluationSettings from '../../components/ds/EvaluationSettings'
import { sourceRows } from '../../ds/sources'

const TABS = [['general', 'General'], ['members', 'Members'], ['catalogs', 'Catalogs'], ['tokens', 'Tokens'], ['evaluation', 'Evaluation']]

function Row({ label, children }) {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-[10rem_1fr] gap-1 sm:gap-4 py-2 border-b border-white/5 text-sm">
      <dt className="text-gray-300 cc-text-label pt-0.5">{label}</dt>
      <dd className="text-gray-200">{children}</dd>
    </div>
  )
}

function SourcesPill() {
  const sources = useStore(s => s.sources)
  const rows = sourceRows(sources)
  if (!rows.length) return <span className="px-2.5 py-1 rounded-full border border-white/15 bg-white/5 cc-text-label font-mono text-gray-200" data-testid="ws-sources-pill">Sources: reading…</span>
  const ok = rows.filter(r => r.state === 'ok').length
  const bad = rows.some(r => r.state === 'down' || r.state === 'silent')
  const tone = bad ? 'border-red-400/40 bg-red-500/10 text-red-200' : ok ? 'border-emerald-400/40 bg-emerald-500/10 text-emerald-200' : 'border-amber-400/40 bg-amber-500/10 text-amber-200'
  return <span className={`px-2.5 py-1 rounded-full border cc-text-label font-mono ${tone}`} data-testid="ws-sources-pill">{bad ? 'Sources need attention' : ok ? 'Sources ok' : 'No sources reporting'} · {ok}/{rows.length}</span>
}

function Chip({ children, tone = 'border-white/15 bg-white/5 text-gray-200' }) {
  return <span className={`px-2.5 py-1 rounded-full border cc-text-label font-mono ${tone}`}>{children}</span>
}

function HeaderCard({ summary, schema, cat, isOrgAdmin }) {
  return (
    <section className="rounded-2xl border border-white/10 bg-gradient-to-br from-cyan-500/10 via-white/[0.03] to-transparent p-5 space-y-3" data-testid="ws-header">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-lg font-bold text-white mr-1">{summary.name}</h2>
        <Chip tone="border-cyan-400/40 bg-cyan-500/10 text-cyan-200">{summary.my_role || (isOrgAdmin ? 'org admin' : 'no role')}</Chip>
        <StatusBadge status={summary.status || 'active'} />
        {summary.department_name ? <Chip>{summary.department_name}</Chip> : null}
        <span className="ml-auto"><SourcesPill /></span>
      </div>
      <div className="grid gap-3 md:grid-cols-2">
        <div><div className="cc-text-label text-gray-300 mb-1">Workspace id</div><CopyField value={summary.id} testid="ws-id-copy" label="Workspace id" hideLabel /></div>
        <div><div className="cc-text-label text-gray-300 mb-1">Proxy URL</div>
          {summary.proxy_public_url ? <CopyField value={summary.proxy_public_url} testid="ws-header-proxy" label="Proxy URL" hideLabel /> : <span className="cc-text-meta text-gray-300">Not set</span>}</div>
      </div>
      <nav aria-label="Runs land in" className="flex flex-wrap items-center gap-1.5 cc-text-meta font-mono text-gray-300">
        <span className="text-gray-300">Runs land in</span>
        {summary.runs_schema_id
          ? <>{cat ? <><Chip>{cat.name}</Chip><span aria-hidden="true">›</span></> : null}<Chip tone="border-cyan-400/40 bg-cyan-500/10 text-cyan-200">{schema ? schema.name : summary.runs_schema_id}</Chip></>
          : <span className="text-gray-300">not set</span>}
      </nav>
    </section>
  )
}

function General({ summary, nodes, isOrgAdmin }) {
  const byId = new Map((nodes || []).map(n => [n.id, n]))
  const schema = summary.runs_schema_id ? byId.get(summary.runs_schema_id) : null
  const cat = schema && schema.parent ? byId.get(schema.parent) : null
  return (
    <div className="max-w-6xl space-y-4" data-testid="ws-general">
      <HeaderCard summary={summary} schema={schema} cat={cat} isOrgAdmin={isOrgAdmin} />
      <SourcesPanel />
      <div className="grid gap-4 lg:grid-cols-2 items-stretch">
        <ReadinessSettings />
        <ProtectionSettings />
      </div>
      <dl className="rounded-xl border border-white/10 bg-white/[0.02] px-4">
        <Row label="Name">{summary.name}</Row>
        <Row label="Department">{summary.department_name ? <span data-testid="ws-department">{summary.department_name}</span> : <span className="text-gray-600">—</span>}</Row>
        <Row label="Description">{summary.description || <span className="text-gray-600">—</span>}</Row>
        <Row label="Runs land in">
          {summary.runs_schema_id
            ? <span>{cat ? `${cat.name} › ` : ''}{schema ? schema.name : ''} <span className="text-gray-600 font-mono text-xs">{summary.runs_schema_id}</span></span>
            : <span className="text-gray-600">not set</span>}
        </Row>
        <Row label="My role">{summary.my_role || (isOrgAdmin ? 'org admin' : '—')}</Row>
        <Row label="Status"><StatusBadge status={summary.status || 'active'} /></Row>
        <Row label="Proxy URL">
          {summary.proxy_public_url
            ? <CopyField value={summary.proxy_public_url} testid="proxy-url" />
            : <span className="text-gray-600">not set (Admin console › Setup)</span>}
        </Row>
      </dl>
      <p className="cc-text-meta text-gray-300">
        Name, description and runs schema are read-only here.
        {isOrgAdmin && <> Org admins change them in the <Link className="text-cyan-300" to={`/account/workspaces/${summary.id}`}>Admin console</Link>.</>}
      </p>
    </div>
  )
}

// Workspace Settings (spec 7.4): General, Members, Catalogs, Tokens; the tab is in the URL (/w/:ws/settings/:tab).
export default function WorkspaceSettings() {
  const { ws, tab } = useParams()
  const summary = useStore(s => s.workspaceSummary)
  const ctx = useStore(s => s.catalogContext)
  const nodes = useStore(s => s.catalogNodes)
  const isOrgAdmin = ctx && ctx.role === 'admin'
  if (!summary || summary.id !== ws) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading the workspace…</div>
  const canManage = summary.my_role === 'admin' || isOrgAdmin
  const tabs = TABS.map(([id, label]) => ({ id, label, render: () => {
    if (id === 'members') return <MembersPanel ws={ws} canManage={canManage} />
    if (id === 'catalogs') return <BindingsPanel ws={ws} bindings={summary.bindings} runsSchemaId={summary.runs_schema_id} nodes={nodes} canEdit={false} />
    if (id === 'evaluation') return <EvaluationSettings />
    if (id === 'tokens') return <TokensPanel ws={ws} summary={summary} canManage={canManage} />
    return <General summary={summary} nodes={nodes} isOrgAdmin={isOrgAdmin} />
  } }))
  return (
    <DetailPage testid="workspace-settings" title="Settings" subtitle={`${summary.name} · ${summary.id}`}
      tabs={tabs} tab={tab || 'general'} tabTo={id => wsPath(ws, `/settings/${id}`)} />
  )
}
