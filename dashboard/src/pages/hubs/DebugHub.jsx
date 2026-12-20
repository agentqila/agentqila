import React from 'react'
import { tabCapability } from '../../ds/hubTabs'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import { useWsTo } from '../../components/ds/useHubBase'
import useLoad from '../../components/ds/useLoad'
import { fetchJson } from '../../runsShared'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { debugHeadline } from '../../ds/hubHeadlines'
import DebugPage from '../DebugPage'
import DebugSetup from '../DebugSetup'
import WhyDo from '../../components/ds/WhyDo'
import { debugTabAction } from '../../ds/spanStory'
import { tabFromLocation } from '../../ds/pageTabs'
import { useLocation } from 'react-router-dom'
import { useStore } from '../../store'
import Debugger from '../Debugger'

// Debug (plan cluster C3): Held requests (the old Debug page, route /debug), Setup (the old Debug setup, /debug/setup,
// gated by ui:debug-setup) and Step through (the old Debugger; /debugger redirects to /debug/step). Bodies unchanged.
// Held requests is not marked adminOnly: the page already shows its own denied and read-only states and the proxy decides
// each privilege (step 2 report, ruling on the Debug tabs).
const TABS = [
  { id: 'held', label: 'Held requests', element: <DebugPage />, capability: tabCapability('debug', 'held'), orgWide: true },
  { id: 'setup', label: 'Setup', element: <DebugSetup />, capability: tabCapability('debug', 'setup') },
  { id: 'step', label: 'Step through', element: <Debugger />, capability: tabCapability('debug', 'step'), orgWide: true },
]

function Headline({ base }) {
  const [res] = useLoad(() => fetchJson('/api/debug/setup'), [], { soft: null })
  const excluded = useExcludedMap()
  const setupOn = !tabCapability('debug', 'setup').some(id => isExcluded(excluded, id))
  const heldOn = !tabCapability('debug', 'held').some(id => isExcluded(excluded, id))
  const h = debugHeadline(res.data, res.loading)
  // only a tab that is shown is linked: an excluded Setup tab is never offered
  const actions = h.on ? (heldOn ? [{ label: 'Open held requests', tab: 'held' }] : []) : (setupOn ? [{ label: 'Show steps to switch it on', tab: 'setup' }] : [])
  return (
    <div className="space-y-1">
    <HubHeadline testid="debug-headline" base={base} defaultTab="held" text={h.text} tone={h.tone}
      actions={actions}
      seeAlso={[{ label: 'Connect an agent', to: '/connect' }]} />
      <TabWhyDo base={base} />
    </div>
  )
}

// the open tab's Why and its next step (plan 2026-11-08 slice S8, Appendix A: the tab's own controls stay on the tab)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const a = debugTabAction(tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || 'held', { role })
  return a ? <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} /> : null
}

export default function DebugHub() {
  const ws = useWsTo()
  const base = ws('/debug')
  return <PageTabs base={base} tabs={TABS} mode="path" defaultTab="held" testid="debug-hub" heading={<h1 className="text-lg font-bold text-white">Debug</h1>} header={<div className="space-y-2">
    <p className="text-xs text-gray-400 font-mono" data-testid="debug-org-only">Organization only: held requests and breakpoints are install-wide, so they are not recorded per department or workspace.</p>
    <Headline base={base} /></div>} />
}
