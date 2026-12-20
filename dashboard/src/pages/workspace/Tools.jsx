import { useState } from 'react'
import PageFrame from '../../components/ds/PageFrame'
import InfoTip from '../../components/ds/InfoTip'
import { Link, useParams } from 'react-router-dom'
import { usedByLabel } from '../../ds/useListView'
import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import CopyField from '../../components/ds/CopyField'
import { accessRows, countOutcome, decisionOutcome, policyLine, reasonText } from '../../ds/toolAccess'
import { clientSnippets, workspaceRows } from '../../ds/mcpGateway'
import { wsApi } from '../../workspaceApi'

// Workspace Tools (slice 2 spec 7.2): the registered tools reachable from this workspace with my access to each (the
// server's verdict, from cc-catalog's tool_filter on my chain), the org policy for unregistered tools, and the last
// 7 days of withheld and refused tools. Shared mode only (App.jsx shows "Available in shared mode" in local mode).

const KIND = { tool: 'tool', mcp_server: 'MCP server' }
// The minute counts' `unregistered` outcome is an unregistered tool that passed under policy `allow` (spec 3), so it is
// not shown here; one withheld under `withhold` is counted `withheld`.
const OUTCOME = { withheld: 'withheld', refused: 'request refused' }

function when(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

// "used by N applications" (explicit use grants), linking to the workspace's Applications page; nothing when none.
function UsedBy({ ws, usedBy, assetId }) {
  const label = usedByLabel(usedBy, assetId)
  return label ? <Link className="text-xs text-cyan-300 underline" to={`/w/${encodeURIComponent(ws)}/connect/applications`}>{label}</Link> : null
}

function useUsedBy(ws) {
  const [{ data }] = useLoad(() => wsApi.resourceUse(ws).catch(() => null), [ws])
  return (data && data.used_by) || {}
}

function Registered({ ws }) {
  const [{ data, loading, error }] = useLoad(() => wsApi.tools(ws), [ws])
  const usedBy = useUsedBy(ws)
  const rows = accessRows(data)
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: r => <span className="font-mono text-gray-200">{r.name}</span> },
    { key: 'kind', label: 'Kind', sortable: true, render: r => KIND[r.kind] },
    { key: 'location', label: 'Catalog › schema', sortable: true },
    { key: 'status', label: 'My access', sortable: true, render: r => <StatusBadge status={r.status} label={r.label} /> },
    { key: 'used_by', label: 'Applications', render: r => <UsedBy ws={ws} usedBy={usedBy} assetId={r.asset_id} /> },
  ]
  return (
    <section className="space-y-2" data-testid="ws-tools-registered">
      <h2 className="text-sm font-semibold text-gray-300">Registered tools</h2>
      {data && <p className="text-xs text-gray-400" data-testid="tool-policy-line">{policyLine(data.policy)}</p>}
      <DataTable columns={columns} rows={rows} rowKey="key" loading={loading} error={error}
        search={{ placeholder: 'Search tools…', fields: ['name', 'location', 'reason_text'] }}
        filters={[
          { key: 'status', label: 'Access', options: [{ value: 'allowed', label: 'allowed' }, { value: 'withheld', label: 'withheld' }] },
          { key: 'kind', label: 'Kind', options: Object.entries(KIND).map(([value, label]) => ({ value, label })) },
        ]}
        empty={{ title: 'No registered tools reach this workspace',
          body: 'An org admin registers tools in a catalog bound to the workspace (Account › Tools).' }} />
    </section>
  )
}

// The MCP gateway (C3 R3): the servers this workspace may browse, the URL an agent connects to, and a client config
// with the token read from ${CC_TOKEN} (a token is never shown here: create one under Settings › Tokens).
function Gateway({ ws }) {
  const [{ data, loading, error }] = useLoad(() => Promise.all([wsApi.mcpServers(ws), wsApi.summary(ws).catch(() => null)]), [ws])
  const [pick, setPick] = useState('')
  const usedBy = useUsedBy(ws)
  const base = data && data[1] ? data[1].proxy_public_url : ''
  const rows = workspaceRows(data && data[0], base)
  const chosen = rows.find(r => r.key === pick) || rows.find(r => r.status === 'approved' && r.full_url) || null
  const snippets = chosen && chosen.full_url ? clientSnippets(chosen.name, chosen.full_url) : []
  const columns = [
    { key: 'name', label: 'Server', sortable: true, render: r => <span className="font-mono text-gray-200">{r.name}</span> },
    { key: 'status', label: 'Status', sortable: true, render: r => <StatusBadge status={r.badge} label={r.status_label} /> },
    { key: 'tools_allowed', label: 'Tools I can use', sortable: true, align: 'right' },
    { key: 'used_by', label: 'Applications', render: r => <UsedBy ws={ws} usedBy={usedBy} assetId={r.asset_id} /> },
    { key: 'url', label: 'Gateway URL', render: r => <span className="font-mono text-[11px] text-gray-400 break-all">{r.full_url || r.url}</span> },
    { key: '_a', label: '', align: 'right', render: r => (r.status === 'approved' && r.full_url ? (
      <button type="button" className="text-[11px] font-mono text-cyan-300 hover:text-cyan-200" aria-label={`Connect ${r.name}`}
        onClick={() => setPick(r.key)}>Connect</button>) : null) },
  ]
  return (
    <section className="space-y-2" data-testid="ws-tools-gateway">
      <h2 className="text-sm font-semibold text-gray-300">MCP gateway</h2>
      <p className="text-xs text-gray-400 flex items-center gap-2">
        Connect to a server&rsquo;s gateway URL with a workspace token.
        <InfoTip label="About the MCP gateway">An agent connects to a server&rsquo;s gateway URL with a workspace token and sees only the tools you are
        granted. AQ holds the server&rsquo;s credential; you never need it.</InfoTip>
      </p>
      {data && !base && <p className="text-xs text-amber-300">The proxy URL is not set (Account › Settings), so the URLs below are paths only.</p>}
      <DataTable columns={columns} rows={rows} rowKey="key" loading={loading} error={error}
        search={{ placeholder: 'Search servers…', fields: ['name'] }}
        empty={{ title: 'No MCP servers in this workspace',
          body: 'An org admin registers and approves MCP servers (Account › Tools › MCP gateway); you see the ones in a schema you may browse.' }} />
      {chosen && snippets.length > 0 && (
        <div className="space-y-2" data-testid="ws-gateway-connect">
          <h3 className="text-xs font-semibold text-gray-400">Connect {chosen.name}</h3>
          <CopyField value={chosen.full_url} label="Gateway URL" testid="gateway-url" />
          {snippets.map(x => <CopyField key={x.id} value={x.text} label={x.label} multiline testid={`gateway-${x.id}`} />)}
          <p className="text-[11px] text-gray-500">
            Set <span className="font-mono">CC_TOKEN</span> to a workspace token from Settings › Tokens. <InfoTip label="About CC_TOKEN">The snippets read it
            from the environment and never contain one.</InfoTip>
          </p>
        </div>
      )}
    </section>
  )
}

function Withheld({ ws }) {
  const [{ data, loading, error }] = useLoad(() => wsApi.toolAccess(ws), [ws])
  const counts = ((data && data.counts) || []).filter(c => c && Object.hasOwn(OUTCOME, c.outcome))
    .map(c => ({ ...c, key: `${c.tool}:${c.outcome}` }))
  // decisionOutcome: an A2A reply finding stored as `withheld` reads as redacted or warned (C3 R4).
  const rows = ((data && data.rows) || []).map(r => ({ ...r, outcome_label: decisionOutcome(r), reason_text: reasonText(r.reason) }))
  const all = data && data.rows_scope === 'all'
  return (
    <>
      <section className="space-y-2" data-testid="ws-tools-withheld">
        <h2 className="text-sm font-semibold text-gray-300">Withheld, last 7 days</h2>
        <DataTable rows={counts} rowKey="key" loading={loading} error={error} columns={[
          { key: 'tool', label: 'Tool', sortable: true, render: c => <span className="font-mono text-gray-200">{c.tool}</span> },
          { key: 'outcome', label: 'Outcome', sortable: true, render: c => (c.outcome === 'withheld' ? countOutcome(c) : OUTCOME[c.outcome]) },
          { key: 'count', label: 'Count', sortable: true, align: 'right' },
          { key: 'last_seen', label: 'Last seen', sortable: true, render: c => when(c.last_seen) }]}
          defaultSort={{ key: 'count', dir: 'desc' }} empty={{ title: 'Nothing withheld in the last 7 days' }} />
      </section>
      <section className="space-y-2" data-testid="ws-tools-decisions">
        <h2 className="text-sm font-semibold text-gray-300">{all ? 'Decisions' : 'My decisions'}</h2>
        <p className="text-[11px] text-gray-500">
          {all ? 'Every withheld or refused tool in this workspace, newest first (at most 500).'
            : 'Your own withheld or refused tools, newest first (at most 500). Workspace admins see everyone’s.'}
        </p>
        <DataTable rows={rows} rowKey="id" loading={loading} columns={[
          { key: 'created_at', label: 'When', sortable: true, render: r => when(r.created_at) },
          ...(all ? [{ key: 'principal_id', label: 'Principal', sortable: true }] : []),
          { key: 'tool', label: 'Tool', sortable: true, render: r => <span className="font-mono text-gray-200">{r.tool}</span> },
          { key: 'phase', label: 'Phase', sortable: true },
          { key: 'outcome_label', label: 'Outcome', sortable: true },
          { key: 'reason_text', label: 'Reason' }]}
          search={{ placeholder: 'Search decisions…', fields: ['tool', 'principal_id', 'reason_text'] }}
          defaultSort={{ key: 'created_at', dir: 'desc' }} empty={{ title: 'No decisions in the last 7 days' }} />
      </section>
    </>
  )
}

export default function Tools() {
  const { ws } = useParams()
  return (
    <div className="space-y-6" data-testid="workspace-tools">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Tools</h1>} />
      <Registered ws={ws} />
      <Gateway ws={ws} />
      <Withheld ws={ws} />
    </div>
  )
}
