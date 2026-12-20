import React from 'react'
import MonitorView from '../../components/ds/MonitorView'
import LookingFromTree from '../../components/ds/LookingFromTree'

/* Account > Control tower (D-E2): the organization roll-up for org admins and org auditors. The server bounds it by the
   caller's scope and answers 403 for anyone without an organization-wide role. */
export default function ControlTower() {
  return <div className="p-4 space-y-3"><LookingFromTree /><MonitorView level="org" /></div>
}
