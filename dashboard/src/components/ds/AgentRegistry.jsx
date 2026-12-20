import React, { useEffect, useState } from 'react'
import DataTable from './DataTable'
import ScopedPipelineGraph from '../PipelineGraphCard'
import OwnerChip, { OwnerSelect } from './OwnerChip'
import { unownedLine } from '../../ds/ownerChip'
import { registryRows, splitRows, linkableApplications, fmtSpend, REGISTRY_EXPLAIN } from '../../ds/applicationsView'

// Workspace agents: one identity per name, linked to many applications (GET agent-registry). Selecting an agent shows its
// applications and how its usage splits between them (GET agent-registry/{name}). Linking is a dropdown of the
// workspace's applications; the server decides who may link (workspace admins) and what a link means.
export function RegistryTable({ data, onOpen, selected }) {
  const rows = registryRows(data)
  const columns = [
    { key: 'name', label: 'Agent', sortable: true, render: r => <button type="button" data-testid={`registry-open-${r.name}`} className={`font-mono underline ${selected === r.name ? 'text-cyan-200' : 'text-cyan-300'}`} onClick={() => onOpen(r.name)}>{r.name}</button> },
    { key: 'ownerText', label: 'Role / owner', sortable: true, render: r => (r.owner_chip ? <OwnerChip chip={r.owner_chip} testid={`agent-owner-${r.name}`} /> : (r.owner || '—')) },
    { key: 'model', label: 'Model', sortable: true },
    { key: 'apps', label: 'Applications', sortable: true },
    { key: 'runs', label: 'Runs', sortable: true, align: 'right' },
    { key: 'cost_usd', label: 'Spend', sortable: true, align: 'right', render: r => fmtSpend(r.cost_usd) },
  ]
  return <DataTable testid="agent-registry" rowKey="id" columns={columns} rows={rows} defaultSort={{ key: 'runs', dir: 'desc' }}
    empty={{ title: 'No agents in this workspace yet', body: 'Agents appear here once an application registers one, or an administrator defines it.' }} />
}

export function AgentSplit({ detail, apps, canLink, onLink, onUnlink, onOwner, busy }) {
  const [choice, setChoice] = useState('')
  const rows = splitRows(detail)
  const options = linkableApplications(apps, detail)
  const columns = [
    { key: 'application', label: 'Application', sortable: true },
    { key: 'runs', label: 'Runs', sortable: true, align: 'right' },
    { key: 'requests', label: 'Requests', sortable: true, align: 'right' },
    { key: 'cost_usd', label: 'Spend', sortable: true, align: 'right', render: r => fmtSpend(r.cost_usd) },
    { key: 'share_pct', label: 'Share', sortable: true, align: 'right', render: r => `${r.share_pct}%` },
    { key: 'act', label: 'Link', render: r => !r.linked ? <span className="text-xs text-amber-200">Not linked</span>
      : canLink ? <button type="button" className="rounded border border-white/20 px-2 py-0.5 text-xs disabled:opacity-40" disabled={busy} onClick={() => onUnlink(r.id)}>Unlink</button> : <span className="text-xs text-gray-500">Linked</span> },
  ]
  return <div className="space-y-2" data-testid="agent-split">
    <h5 className="text-sm font-bold">{detail?.name} {detail?.owner_chip ? <OwnerChip chip={detail.owner_chip} testid="agent-detail-owner" /> : null}</h5>
    {canLink && onOwner ? <label className="flex flex-wrap items-center gap-2 text-xs text-gray-300">Accountable owner <OwnerSelect value={detail?.owner_principal_id || ''} disabled={busy} testid="agent-owner-select" label="Accountable owner" onChange={onOwner} /></label> : null}
    <DataTable testid="agent-applications" rowKey="id" columns={columns} rows={rows} defaultSort={{ key: 'share_pct', dir: 'desc' }}
      empty={{ title: 'Not linked to an application', body: 'Link this agent to the applications that run it.' }} />
    {canLink ? <div className="flex flex-wrap items-center gap-2">
      <label className="text-xs text-gray-300">Link to application <select className="ml-1 rounded border border-white/20 bg-transparent px-1 py-0.5" value={choice} onChange={e => setChoice(e.target.value)}>
        <option value="">Choose an application</option>
        {options.map(a => <option key={a.application_id} value={a.application_id}>{a.environment ? `${a.name} / ${a.environment}` : a.name}</option>)}
      </select></label>
      <button type="button" className="rounded border border-cyan-400/40 px-2 py-0.5 text-xs text-cyan-300 disabled:opacity-40" disabled={busy || !choice} onClick={() => { onLink(choice); setChoice('') }}>Link</button>
    </div> : null}
  </div>
}

export default function AgentRegistry({ workspace, apps, isAdmin, request }) {
  const base = `/api/w/${encodeURIComponent(workspace)}/agent-registry`
  const [data, setData] = useState(null)
  const [open, setOpen] = useState('')
  const [detail, setDetail] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const failure = e => { if (e.name !== 'AbortError') setError(e.message) }
  useEffect(() => {
    let live = true
    setData(null); setError('')
    request(base).then(d => { if (live) setData(d) }, e => { if (live) failure(e) })
    return () => { live = false }
  }, [base])
  useEffect(() => {
    if (!open) { setDetail(null); return undefined }
    let live = true
    request(`${base}/${encodeURIComponent(open)}`).then(d => { if (live) setDetail(d) }, e => { if (live) failure(e) })
    return () => { live = false }
  }, [base, open])
  const change = async (method, application) => {
    setBusy(true); setError('')
    try {
      setDetail(await request(`${base}/${encodeURIComponent(open)}/applications/${encodeURIComponent(application)}`, method))
      setData(await request(base))
    } catch (e) { failure(e) } finally { setBusy(false) }
  }
  const setOwner = async id => {
    setBusy(true); setError('')
    try {
      // the definition is sent whole (owner text, model, tools) with the person; the server leaves nothing else changed
      setDetail(await request(`${base}/${encodeURIComponent(open)}`, 'PUT', { owner: detail.owner || null, model: detail.model || null, tools: detail.tools || [], owner_principal_id: id || null }))
      setData(await request(base))
    } catch (e) { failure(e) } finally { setBusy(false) }
  }
  const unowned = unownedLine(data?.owners?.unowned || 0, 'agent')
  return <section className="space-y-2" data-testid="agent-registry-section">
    <h4 className="text-white">Workspace agents</h4>
    <p className="text-xs text-gray-400">{REGISTRY_EXPLAIN}</p>
    {unowned ? <p className="text-xs text-amber-300" role="status" data-testid="agents-unowned">{unowned}{isAdmin ? ' Open an agent to choose one.' : ''}</p> : null}
    {error ? <p role="alert" className="text-xs text-red-300">Agents unavailable: {error}</p> : null}
    {data ? <RegistryTable data={data} selected={open} onOpen={setOpen} /> : error ? null : <p className="text-xs text-gray-400">Loading agents...</p>}
    {open && detail ? <AgentSplit detail={detail} apps={apps} canLink={isAdmin} busy={busy} onLink={a => change('PUT', a)} onUnlink={a => change('DELETE', a)} onOwner={setOwner} /> : null}
    {open && detail ? <ScopedPipelineGraph key={`${workspace}/${open}/pipeline`} kind="agent" testid="agent-pipeline" spec={{ base: `${base}/${encodeURIComponent(open)}/pipeline`, params: {} }} load={u => request(u)} /> : null}
  </section>
}
