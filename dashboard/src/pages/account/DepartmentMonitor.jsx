import React from 'react'
import { useParams } from 'react-router-dom'
import MonitorView from '../../components/ds/MonitorView'
import LookingFromTree from '../../components/ds/LookingFromTree'

/* Department > Monitor (D-E2): the department's roll-up (its workspaces only), policy conformance, budget burn and
   forecast, onboarding queue. A department outside the caller's scope answers 404 on the server. */
export default function DepartmentMonitor() {
  const { dep } = useParams()
  return <div className="p-4 space-y-3"><LookingFromTree /><MonitorView level="department" id={dep} /></div>
}
