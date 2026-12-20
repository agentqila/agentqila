import React from 'react'
import PageFrame from '../components/ds/PageFrame'
import CatalogHealthStrip from '../components/ds/CatalogHealthStrip'
import MonitorView from '../components/ds/MonitorView'
import { ActionsListView } from '../components/actions/ActionPanels'

/* Local mode > Actions (key control-tower): the Action Center's full list (state buttons, Open / Snoozed / Done tabs; no
   level picker on a local install) above the same roll-up a shared install's org admin sees (/api/monitor/org),
   collapsed to the one workspace of a single-user install. */
export default function LocalControlTower() {
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Actions</h1>} testid="local-control-tower">
      <CatalogHealthStrip />
      <ActionsListView />
      <MonitorView level="org" collapsed />
    </PageFrame>
  )
}
