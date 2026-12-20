import { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import PageFrame from '../../components/ds/PageFrame'
import { useParams } from 'react-router-dom'
import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import CopyField from '../../components/ds/CopyField'
import { clientSnippets, workspaceRows } from '../../ds/a2aGateway'
import { wsApi } from '../../workspaceApi'
import AgentStatusPanel from '../../components/ds/AgentStatusPanel'

// Workspace Agents (C3 R4): the A2A agents this workspace may browse, whether I may call each (the server's answer,
// from cc-catalog's agent_decide on my chain), the gateway URL an A2A client connects to, and client snippets with
// the token read from ${CC_TOKEN} (a token is never shown here: create one under Settings › Tokens). The remote
// agent's own address and credential are never shown: AQ holds them. Shared mode only.

export default function Agents({ ws: wsProp } = {}) {
  const params = useParams()
  const ws = wsProp || params.ws
  const [{ data, loading, error }] = useLoad(() => Promise.all([wsApi.agents(ws), wsApi.summary(ws).catch(() => null)]), [ws])
  const [pick, setPick] = useState('')
  const base = data && data[1] ? data[1].proxy_public_url : ''
  const rows = workspaceRows(data && data[0], base)
  const chosen = rows.find(r => r.key === pick) || rows.find(r => r.may_call && r.full_url) || null
  const snippets = chosen && chosen.full_url ? clientSnippets(chosen.name, chosen.full_url, chosen.full_card_url) : []
  const columns = [
    { key: 'name', label: 'Agent', sortable: true, render: r => <span className="font-mono text-gray-200">{r.name}</span> },
    { key: 'location', label: 'Catalog › schema', sortable: true, render: r => <span className="text-gray-300">{r.location || '—'}</span> },
    { key: 'status', label: 'Status', sortable: true, render: r => <StatusBadge status={r.badge} label={r.status_label} /> },
    { key: 'may_call', label: 'My access', render: r => <StatusBadge status={r.may_call ? 'allowed' : 'withheld'} label={r.call_label} /> },
    { key: 'url', label: 'Gateway URL', render: r => <span className="font-mono text-[11px] text-gray-400 break-all">{r.full_url || r.url}</span> },
    { key: '_a', label: '', align: 'right', render: r => (r.may_call && r.full_url ? (
      <button type="button" className="text-[11px] font-mono text-cyan-300 hover:text-cyan-200" aria-label={`Connect ${r.name}`}
        onClick={() => setPick(r.key)}>Connect</button>) : null) },
  ]
  return (
    <div className="space-y-6" data-testid="workspace-agents">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Agents</h1>} />
      <AgentStatusPanel workspace={ws} department={data?.[1]?.department_name} />
      <section className="space-y-2" data-testid="ws-agents-gateway">
        <h2 className="text-sm font-semibold text-gray-300">A2A gateway</h2>
        <p className="text-xs text-gray-400 flex items-center gap-2">
          Call an agent&rsquo;s gateway URL with a workspace token.
          <InfoTip label="About the A2A gateway">An A2A 1.0 client calls an agent&rsquo;s gateway URL with a workspace token. AQ checks your access, scans what
          goes in and comes out, and holds the agent&rsquo;s credential; you never need it.</InfoTip>
        </p>
        {data && !base && <p className="text-xs text-amber-300">The proxy URL is not set (Account › Settings), so the URLs below are paths only.</p>}
        <DataTable columns={columns} rows={rows} rowKey="key" loading={loading} error={error}
          search={{ placeholder: 'Search agents…', fields: ['name'] }}
          empty={{ title: 'No A2A agents in this workspace',
            body: 'An org admin registers and approves agents (Account › Agents › A2A gateway); you see the ones in a schema you may browse.' }} />
        {chosen && snippets.length > 0 && (
          <div className="space-y-2" data-testid="ws-agent-connect">
            <h3 className="text-xs font-semibold text-gray-400">Connect {chosen.name}</h3>
            <CopyField value={chosen.full_url} label="Gateway URL" testid="agent-gateway-url" />
            {snippets.map(x => <CopyField key={x.id} value={x.text} label={x.label} multiline testid={`agent-${x.id}`} />)}
            <p className="text-[11px] text-gray-500">
              Set <span className="font-mono">CC_TOKEN</span> to a workspace token from Settings › Tokens. <InfoTip label="About CC_TOKEN">The snippets read
              it from the environment and never contain one.</InfoTip>
            </p>
          </div>
        )}
      </section>
    </div>
  )
}
