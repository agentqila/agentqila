import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { orgTreeApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { pickStep } from '../../ds/orgTreeNav'
import Alert from './Alert'
import Collapsible from './Collapsible'
import ProfileMapping from './ProfileMapping'
import ApplicationsPanel from './ApplicationsPanel'
import SharedOnlyGate from './SharedOnlyGate'
import { StatusChip, Skeleton } from './OrgTreePanels'
import Connect from '../../pages/Connect'
import WorkspaceAgents from '../../pages/workspace/Agents'
import WorkspaceProjects from '../../pages/workspace/Projects'

// The Setup tab of a workspace: after the workspace is built, set up one OR MORE clients (Claude Code, Codex, the embedded SDK and the
// others the Connect page supports), then its applications, agents and projects. Each step shows how many it has (the server's count,
// Rust org_tree tab_setup) and is done once it has one. The steps REUSE the existing pages' components scoped to this workspace; the
// Build pages and their routes are unchanged.

/** The clients routed to this workspace, with the status the server gives each (one read of the Clients group of the tree). */
export function ClientList({ ws, version }) {
  const [st, setSt] = useState({ state: 'loading', rows: [] })
  useEffect(() => {
    let live = true
    setSt({ state: 'loading', rows: [] })
    orgTreeApi.read({ parent: `grp:${ws}:clients` }).then(r => { if (live) setSt({ state: 'ready', rows: r.nodes || [] }) },
      e => { if (live && !isScopeChange(e)) setSt({ state: 'error', rows: [], error: e.message || 'The clients could not be read.' }) })
    return () => { live = false }
  }, [ws, version])
  if (st.state === 'loading') return <Skeleton rows={2} label="Loading the clients of this workspace" />
  if (st.state === 'error') return <Alert tone="error">{st.error}</Alert>
  if (!st.rows.length) return <p className="text-xs text-gray-500" data-testid="setup-clients-empty">No client is routed to this workspace yet. Add one below.</p>
  return (
    <ul className="divide-y divide-white/5 rounded-lg border border-white/10" aria-label="Clients of this workspace" data-testid="setup-clients">
      {st.rows.map(c => (
        <li key={c.id} className="flex flex-wrap items-center gap-2 px-3 py-2 text-sm" data-testid={`setup-client-${c.name}`}>
          <span className="font-mono text-gray-100">{c.name}</span>
          <StatusChip status={c.status && c.status.activity} />
          {c.badges && c.badges.routed_by ? <span className="text-xs text-gray-500">routed by {c.badges.routed_by}</span> : null}
        </li>
      ))}
    </ul>
  )
}

function ClientsStep({ ws, canEdit }) {
  const [version, setVersion] = useState(0)
  return (
    <div className="space-y-3">
      <ClientList ws={ws} version={version} />
      <button type="button" className="text-xs text-cyan-300 hover:underline" onClick={() => setVersion(v => v + 1)} data-testid="setup-clients-refresh">Refresh the list after adding a client</button>
      <div className="space-y-1">
        <h4 className="text-xs font-semibold text-gray-300">Add another client</h4>
        <p className="text-xs text-gray-500">Route a client profile to this workspace, then copy its connection snippet below. Add as many clients as you use.</p>
        <ProfileMapping ws={ws} canManage={canEdit} />
      </div>
      <Collapsible title="Connection snippets and check" summary="how a client reaches this install" defaultOpen={false} testid="setup-connect" nested><Connect /></Collapsible>
    </div>
  )
}

function StepBody({ step, ws, canEdit }) {
  if (step === 'clients') return <ClientsStep ws={ws} canEdit={canEdit} />
  if (step === 'applications') return <ApplicationsPanel workspace={ws} />
  if (step === 'agents') {
    return (
      <div className="space-y-2">
        <p className="text-xs text-gray-500">Agents are discovered from their first request and listed under Agents in the tree. The agents this workspace may call:</p>
        <SharedOnlyGate probe="wsAgents" ws={ws}><WorkspaceAgents ws={ws} /></SharedOnlyGate>
      </div>
    )
  }
  if (step === 'projects') return <SharedOnlyGate probe="wsProjects" ws={ws}><WorkspaceProjects ws={ws} /></SharedOnlyGate>
  return null
}

export default function SetupPanel({ data, node, step: wanted, onStep }) {
  const steps = data.steps || []
  const open = pickStep(steps, wanted)
  if (!steps.length) return <Alert tone="info">There is nothing to set up for this node.</Alert>
  return (
    <div className="space-y-3" data-testid="org-tab-setup">
      <p className="text-sm text-gray-300" role="status" data-testid="setup-summary">{data.done} of {data.total} steps done in {node.name}. {data.can_edit ? '' : 'You may look at this workspace, not change it.'}</p>
      <ol className="space-y-2" aria-label="Workspace setup steps">
        {steps.map((s, i) => {
          const isOpen = s.key === open
          return (
            <li key={s.key} className="rounded-lg border border-white/10" data-testid={`setup-step-${s.key}`} data-done={s.done ? 'true' : 'false'}>
              <h3>
                <button type="button" aria-expanded={isOpen} aria-controls={`setup-body-${s.key}`} onClick={() => onStep(isOpen ? '' : s.key)}
                  className="flex w-full flex-wrap items-center gap-2 px-3 py-2 text-left text-sm text-gray-100 focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded-lg">
                  <span aria-hidden="true" className="inline-flex h-5 w-5 items-center justify-center rounded-full border border-white/20 cc-text-label text-gray-400">{i + 1}</span>
                  <span className="font-semibold">{s.label}</span>
                  <span className="text-xs text-gray-400" data-testid={`setup-count-${s.key}`}>{s.count} {s.count === 1 ? s.noun : `${s.noun}s`}</span>
                  <span className={`ml-auto rounded border px-1.5 py-0.5 cc-text-label ${s.done ? 'text-emerald-300 border-emerald-400/40' : 'text-gray-400 border-white/15'}`}>
                    <span aria-hidden="true">{s.done ? '● ' : '○ '}</span>{s.done ? 'Done' : 'Not done'}
                  </span>
                </button>
              </h3>
              {isOpen && (
                <div id={`setup-body-${s.key}`} role="region" aria-label={s.label} className="space-y-2 border-t border-white/10 px-3 py-3">
                  <p className="text-xs text-gray-500">{s.help}</p>
                  <StepBody step={s.key} ws={node.id} canEdit={!!data.can_edit} />
                </div>
              )}
            </li>
          )
        })}
      </ol>
      <p className="text-xs text-gray-500">The same pages stay in the Build section: <Link className="text-cyan-300 hover:underline" to="/connect">Connect</Link>.</p>
    </div>
  )
}
