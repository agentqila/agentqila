import React from 'react'
import { useParams } from 'react-router-dom'
import { useStore } from '../../../store'
import Overview from '../../../pages/Overview'
import EditableDashboardView from './Editor'
import ViewSwitch, { useView } from './ViewSwitch'
import useWidgetFlag from './useWidgetFlag'
import { OverviewData, BudgetOverride } from './OverviewPanels'

const WINDOWS = ['24h', '7d', '30d']

/* The Overview's Dashboard view: the curated (or workspace default) dashboard, its panels fed by the same reads as Classic. */
export function OverviewDashboard({ toolbar, initial }) {
  const { ws } = useParams()
  const shared = useStore((s) => s.catalogContext && s.catalogContext.mode === 'shared')
  // The workspace budget tile is a read of its own in Classic (shared mode inside a workspace): the dashboard uses the same tile.
  const overrides = shared && ws ? { tile_budget: BudgetOverride } : undefined
  return <EditableDashboardView page="overview" windowIds={WINDOWS} Provider={OverviewData} overrides={overrides} toolbar={toolbar} initial={initial} />
}

/* The Today tab of the Overview hub: the header switch "Dashboard | Classic" over either view. The instance flag only picks
   the default; the choice is remembered per browser. Classic is the page as it always was. */
export default function OverviewSwitch() {
  const flag = useWidgetFlag()
  const [view, setView] = useView('overview', flag)
  return (
    <div className="space-y-3" data-testid="overview-switch" data-view={view}>
      <div className="flex justify-end"><ViewSwitch page="overview" view={view} onChange={setView} /></div>
      {view === 'dashboard' ? <OverviewDashboard /> : <Overview />}
    </div>
  )
}
