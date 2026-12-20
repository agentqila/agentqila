import React from 'react'
import FirstRunEmpty from '../../components/ds/FirstRunEmpty'
import { tabCapability } from '../../ds/hubTabs'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import WhyDo from '../../components/ds/WhyDo'
import { incidentTabAction } from '../../ds/incidentStory'
import { tabFromLocation } from '../../ds/pageTabs'
import { useLocation } from 'react-router-dom'
import { useWsTo, useOrgRead } from '../../components/ds/useHubBase'
import useLoad from '../../components/ds/useLoad'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { fetchJson } from '../../runsShared'
import { incidentsHeadline, REFUSED, LIMITED_HEADLINE } from '../../ds/hubHeadlines'
import IncidentPage from '../run/IncidentPage'
import Anomalies from '../Anomalies'
import Rogue from '../Rogue'

// Incidents (plan cluster C2): Open (the incident list and review), Feed (the old Anomalies page), Flagged agent (the old
// Rogue page). Each body is the existing page, mounted unchanged. Capabilities (docs/capabilities.md): ui:incidents gates
// Open; feature:anomaly-detector gates Feed and Flagged agent.
const TABS = [
  { id: 'open', label: 'Open', element: <IncidentPage />, capability: tabCapability('incidents', 'open'), orgWide: true },
  { id: 'feed', label: 'Feed', element: <Anomalies />, capability: tabCapability('incidents', 'feed'), orgWide: true },
  { id: 'agent', label: 'Flagged agent', element: <Rogue />, capability: tabCapability('incidents', 'agent'), orgWide: true },
]

function Headline({ base }) {
  const excluded = useExcludedMap()
  const gate = useOrgRead()
  const limited = gate === 'limited'
  const listOn = !isExcluded(excluded, 'ui:incidents')
  const detectorOff = tabCapability('incidents', 'feed').some(id => isExcluded(excluded, id))
  const [r] = useLoad(() => gate !== 'ok' ? Promise.resolve([null, null]) : Promise.all([
    detectorOff ? Promise.resolve(null) : fetchJson('/api/anomaly/status').catch(() => REFUSED),
    listOn ? fetchJson('/api/incidents').catch(() => null) : Promise.resolve(null),
  ]), [listOn, detectorOff, gate])
  const [status, list] = r.data || [null, null]
  const h = limited ? LIMITED_HEADLINE : incidentsHeadline({ status, incidents: list && list.incidents, loading: gate === 'wait' || (r.loading && !r.data), excluded: detectorOff })
  return (
    <div className="space-y-1">
    <HubHeadline testid="incidents-headline" base={base} defaultTab="open" text={h.text} tone={h.tone}
      actions={[...(listOn ? [{ label: 'Review a run as an incident', tab: 'open' }] : []), ...(detectorOff ? [] : [{ label: 'Open the anomaly feed', tab: 'feed' }])]}
      seeAlso={[{ label: 'Runs', to: '/runs' }, { label: 'Guard firings', to: '/guard' }]} />
      <TabWhyDo base={base} />
    </div>
  )
}

// the open tab's Why and its one action (plan 2026-11-08 slice S7, Appendix A)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const a = incidentTabAction(tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || 'open')
  return a ? <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} /> : null
}

export default function IncidentsHub() {
  const ws = useWsTo()
  const base = ws('/incidents')
  return <PageTabs base={base} tabs={TABS} mode="path" defaultTab="open" testid="incidents-hub" heading={<h1 className="text-lg font-bold text-white">Incidents</h1>} header={<div className="space-y-2">
    <p className="text-xs text-gray-400 font-mono" data-testid="incidents-org-only">Organization only: incidents come from install-wide aggregates, so they are not recorded per department or workspace yet.</p>
    <FirstRunEmpty page="incidents"><Headline base={base} /></FirstRunEmpty></div>} />
}
