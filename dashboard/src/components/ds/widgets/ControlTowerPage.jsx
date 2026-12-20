import React from 'react'
import ControlTowerView from '../ControlTowerView'
import EditableDashboardView from './Editor'
import ViewSwitch, { useView } from './ViewSwitch'
import useWidgetFlag from './useWidgetFlag'

const WINDOWS = ['24h', '7d', '30d']

/* The Control tower with the header switch "Dashboard | Classic". Classic is ControlTowerView as it always was. In the
   Dashboard view only the four metric tiles and the trend are widgets (section 15 call 1); the verdict, platform health, signals,
   alerts, access hygiene, change feed and cards are the same ControlTowerView components in place (the curated dashboard lists
   them as `fixed_panels`). The page's own window select drives the widgets, so both views read the same range. */
/* The Dashboard view's tiles + trend of the Control tower: the editable dashboard without its filter bar, footer or guide (the page's window select drives it). */
export function ControlTowerTiles({ win, initial }) {
  return <EditableDashboardView page="control_tower" bare windowIds={WINDOWS} filter={{ range: win }} hideFilterBar initial={initial} />
}

export default function ControlTowerPage({ collapsed = false }) {
  const flag = useWidgetFlag()
  const [view, setView] = useView('control_tower', flag)
  const tilesSlot = view === 'dashboard'
    ? (win) => <ControlTowerTiles win={win} />
    : null
  return <ControlTowerView collapsed={collapsed} headerExtra={<ViewSwitch page="control_tower" view={view} onChange={setView} />} tilesSlot={tilesSlot} />
}
