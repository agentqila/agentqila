import React, { useEffect, useState } from 'react'
import { orgTreeApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import Alert from './Alert'
import { OverviewPanel, Skeleton } from './OrgTreePanels'
import { FeaturesPanel, MembersPanel } from './OrgTreeSettings'
import { CostPanel, OrgLevelPanel } from './OrgTreeBudget'
import { OpenLinks } from './OrgTreeSettings'
import MonitorView from './MonitorView'
import { LeafPanel } from './OrgTreeLeaf'
import SetupPanel from './OrgTreeSetup'

// One tab of the selected node. The tab's data is one call (`?select=<node>&tab=<tab>`), loaded when the tab opens, with a
// loading, an error and (in the panels) an empty state. The server's answer carries every value, its source, whether it may
// be changed and why not, and the dropdown options; the panels draw exactly that.
// The Monitor tab: the Control tower roll-up of THIS node. The data is the existing roll-up route of the node's level (the server names it in
// `data.api` and bounds it by the viewer); the same component draws the full page.
export function MonitorPanel({ data, node }) {
  return (
    <div className="space-y-3" data-testid="org-tab-monitor">
      <MonitorView level={data.level} id={data.level === 'org' ? undefined : node.id} compact />
      <OpenLinks links={data.links} />
    </div>
  )
}

export default function OrgTreeTabPanel({ node, tab, onSelect, onChanged, step = '', onStep = () => {} }) {
  const [st, setSt] = useState({ state: 'loading', data: null, error: '' })
  const [n, setN] = useState(0)
  useEffect(() => {
    let live = true
    setSt({ state: 'loading', data: null, error: '' })
    orgTreeApi.read({ select: node.id, tab }).then(r => {
      if (live) setSt({ state: 'ready', data: r.tab, error: '' })
    }, e => { if (live && !isScopeChange(e)) setSt({ state: 'error', data: null, error: e.message || 'This tab could not be read.' }) })
    return () => { live = false }
  }, [node.id, tab, n])
  if (st.state === 'loading') return <Skeleton rows={5} label="Loading this tab" />
  if (st.state === 'error') return <Alert tone="error" title="This tab could not be loaded" action={<button type="button" className="underline" onClick={() => setN(x => x + 1)}>Try again</button>}>{st.error}</Alert>
  const d = st.data || {}
  if (tab === 'overview' && d.leaf) return <LeafPanel data={d} />
  if (tab === 'overview') return <OverviewPanel data={d} onSelect={onSelect} />
  if (tab === 'setup') return <SetupPanel data={d} node={node} step={step} onStep={onStep} />
  if (tab === 'members') return <MembersPanel data={d} node={node} onChanged={onChanged} />
  if (tab === 'features') return <FeaturesPanel data={d} node={node} onChanged={onChanged} />
  if (tab === 'monitor') return <MonitorPanel data={d} node={node} />
  if (tab === 'cost') return <CostPanel data={d} node={node} onChanged={onChanged} />
  if (tab === 'connectors') return <OrgLevelPanel data={d} node={node} noun="connectors" />
  if (tab === 'compliance') return <OrgLevelPanel data={d} node={node} noun="compliance frameworks" />
  return <Alert tone="info">This tab is not available in this build.</Alert>
}
