import React from 'react'
import { useLocation } from 'react-router-dom'
import { parseWsPath, wsPath } from '../../shell'
import MonitorView from '../../components/ds/MonitorView'
import PageFrame from '../../components/ds/PageFrame'
import LookingFromTree from '../../components/ds/LookingFromTree'
import CatalogHealthStrip from '../../components/ds/CatalogHealthStrip'
import { ActionsListView } from '../../components/actions/ActionPanels'

/* Workspace > Actions (key control-tower, shared mode): the same Action Center the local /control-tower page shows (catalog health strip,
   the actions list with the level picker the server offers, tabs, escalated to you, below you) above the workspace roll-up. */
/* Workspace > Monitor (D-E2): applications and agents health, runs, cost, evaluation, would-deny, tokens and members
   (person-level counts withheld below the aggregate-only floor). */
export default function WorkspaceMonitor() {
  const { pathname } = useLocation()
  const ws = parseWsPath(pathname)?.ws
  return <PageFrame heading={<h1 className="text-lg font-bold text-white">Actions</h1>} testid="workspace-actions"><LookingFromTree />
    {ws ? <><CatalogHealthStrip base={wsPath(ws, '/context-catalog')} /><ActionsListView /><MonitorView level="workspace" id={ws} /></> : <p>Select a workspace.</p>}</PageFrame>
}
