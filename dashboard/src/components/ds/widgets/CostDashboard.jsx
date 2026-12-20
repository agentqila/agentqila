import React from 'react'
import { useStore } from '../../../store'
import EditableDashboardView from './Editor'
import { AccountCostData, CompressionData, WorkspaceSpendTable } from './CostPanels'

const LOCAL_WINDOWS = ['24h', '7d', '30d']
const ACCOUNT_WINDOWS = ['period', '7d', '30d', '90d']

/* Both providers of the Cost dashboard: the Savings tab's reads and the account cost read. */
function CostProvider({ range, children }) {
  return <CompressionData range={range}><AccountCostData range={range}>{children}</AccountCostData></CompressionData>
}

/* The Cost dashboard (curated "Cost", or the workspace default): the local Cost hub's Overview tab, and the account Cost page's
   Overview in shared mode. `account` picks the account page's own ranges (this month, 7, 30, 90 days); the hub keeps the Savings
   tab's (24 h, 7, 30 days). In shared mode the by-workspace table is the account page's own table (budget status, forecast, cache,
   compression, requests, blocked), because the query route answers one metric per widget. */
export default function CostDashboard({ account = false, toolbar, initial }) {
  const shared = useStore((s) => s.catalogContext && s.catalogContext.mode === 'shared')
  const overrides = shared ? { cost_by_workspace: WorkspaceSpendTable } : undefined
  return <EditableDashboardView page="cost" windowIds={account ? ACCOUNT_WINDOWS : LOCAL_WINDOWS} Provider={CostProvider} overrides={overrides} toolbar={toolbar} initial={initial} />
}
