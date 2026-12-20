import React from 'react'
import { Overview } from '../../../pages/account/Cost'
import CostDashboard from './CostDashboard'
import ViewSwitch, { useView } from './ViewSwitch'
import useWidgetFlag from './useWidgetFlag'

/* The Overview tab of the account Cost page with the header switch "Dashboard | Classic": Classic is the page's own Overview
   (unchanged), the dashboard is the curated Cost dashboard. Loaded lazily by pages/account/Cost.jsx (which this module imports). */
export default function AccountCostOverview() {
  const flag = useWidgetFlag()
  const [view, setView] = useView('cost', flag)
  return (
    <div className="space-y-3" data-testid="account-cost-switch" data-view={view}>
      <div className="flex justify-end"><ViewSwitch page="cost" view={view} onChange={setView} /></div>
      {view === 'dashboard' ? <CostDashboard account /> : <Overview />}
    </div>
  )
}
