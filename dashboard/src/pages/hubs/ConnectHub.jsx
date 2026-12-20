import React, { useEffect } from 'react'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import SourcesPanel from '../../components/ds/SourcesPanel'
import RoutingPanel from '../../components/ds/RoutingPanel'
import ApplicationsPanel from '../../components/ds/ApplicationsPanel'
import { refreshSources } from '../../components/ds/SourcesChip'
import { useWsTo } from '../../components/ds/useHubBase'
import { useStore } from '../../store'
import { tabCapability } from '../../ds/hubTabs'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { connectHeadline } from '../../ds/hubHeadlines'
import Connect from '../Connect'
import WhyDo from '../../components/ds/WhyDo'
import { connectTabAction } from '../../ds/spanStory'
import { tabFromLocation } from '../../ds/pageTabs'
import { useLocation } from 'react-router-dom'
import Playground from '../Playground'
import { CONNECT_TITLE, CONNECT_DESC, CONNECT_TABS } from '../../ds/connectLabels'

// Connect (plan cluster C8), at /connect: Set up a client (the old Connect an agent page, default tab id 'connect'), Sources (the data sources panel that
// used to sit in Settings; the header chip opens it) and Playground (the old Playground). Old URL: /playground ->
// /connect/playground. Debug is not a tab here: it stays its own page (Debug > Setup), linked from the headline.
//
// ui:connect and ui:sources are independent: excluding ui:connect hides the Connect tab but Sources stays reachable (and the chip links
// to it), and excluding ui:sources hides only the Sources tab, the chip and the "moved" link in Settings. Playground is `ui:playground`.
// each tab's body opens with its one-line description (the strings live in ds/connectLabels.js)
function Intro({ id, children }) {
  return <div className="space-y-3"><p className="cc-text-label text-gray-500 font-mono" data-testid={`connect-intro-${id}`}>{CONNECT_TABS[id].desc}</p>{children}</div>
}
const tab = (id, element, extra) => ({ id, label: CONNECT_TABS[id].label, element: <Intro id={id}>{element}</Intro>, capability: tabCapability('connect', id), ...extra })
const tabs = [
  tab('applications', <ApplicationsPanel />),
  tab('connect', <Connect />),
  tab('sources', <SourcesPanel />),
  tab('routing', <RoutingPanel />),
  tab('playground', <Playground />, { orgWide: true }),
]

function Headline({ base }) {
  const excluded = useExcludedMap()
  const sourcesOn = !tabCapability('connect', 'sources').some(id => isExcluded(excluded, id))
  const connectOn = !tabCapability('connect', 'connect').some(id => isExcluded(excluded, id))
  const sources = useStore((s) => s.sources)
  const error = useStore((s) => s.sourcesError)
  useEffect(() => { if (sourcesOn && !useStore.getState().sources) refreshSources() }, [sourcesOn])
  const h = connectHeadline(sourcesOn ? sources : null, sourcesOn ? error : '', { excluded: !sourcesOn })
  return (
    <div className="space-y-1">
    <HubHeadline testid="connect-headline" base={base} defaultTab="connect" text={h.text} tone={h.tone}
      actions={[...(connectOn ? [{ label: 'Copy the snippet and run the check', tab: 'connect' }] : []), ...(sourcesOn ? [{ label: 'See every source', tab: 'sources' }] : [])]}
      seeAlso={[{ label: 'Debug setup', to: '/debug/setup' }]} />
      <TabWhyDo base={base} />
    </div>
  )
}

// the open tab's Why and its next step (plan 2026-11-08 slice S8, Appendix A: the tab's own controls stay on the tab)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const a = connectTabAction(tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || 'connect', { role })
  return a ? <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} /> : null
}

export default function ConnectHub() {
  const ws = useWsTo()
  const base = ws('/connect')
  const loc = useLocation()
  // Applications is a tab of the Admin Workspaces row (it has no sidebar row of its own): its tab is drawn only on its own page, so the strip of the other Connect
  // pages does not give a second path to it (navigation rule 5; owner decision D7).
  const onApps = tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) === 'applications'
  const shown = onApps ? tabs : tabs.filter(t => t.id !== 'applications')
  return <PageTabs base={base} tabs={shown} mode="path" defaultTab="connect" testid="connect-hub" heading={<h1 className="text-lg font-bold text-white" data-testid="connect-title">{CONNECT_TITLE}</h1>} about={CONNECT_DESC} header={<Headline base={base} />} />
}
