import React from 'react'
import FirstRunEmpty from '../../components/ds/FirstRunEmpty'
import ViewLevelSwitcher from '../../components/ds/ViewLevelSwitcher'
import { Link, useLocation } from 'react-router-dom'
import WhyDo from '../../components/ds/WhyDo'
import { guardTabAction, paramRule, paramTool, topRuleOf } from '../../ds/guardStory'
import { tabFromLocation } from '../../ds/pageTabs'
import { useStore } from '../../store'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import { useWsTo, useOrgRead } from '../../components/ds/useHubBase'
import useLoad from '../../components/ds/useLoad'
import { fetchJson } from '../../runsShared'
import { tabHref } from '../../ds/pageTabs'
import { tabCapability } from '../../ds/hubTabs'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { safetyHeadline, REFUSED, LIMITED_HEADLINE } from '../../ds/hubHeadlines'
import Guard from '../Guard'
import Security from '../Security'
import Alerts from '../Alerts'
import ToolDecisions from '../ToolDecisions'
import Attachments from '../Attachments'
import Approvals from '../Approvals'

// Safety (plan cluster C6), served at /guard: Guard (the old Guard page with its six inner tabs, unchanged), Security, Alerts,
// Tool decisions, Attachments. Old URLs /security /alerts /tool-decisions /attachments redirect to /guard/<tab>. Each tab is
// gated by the ids of the page it came from (hubTabs.js); the page bodies are mounted unchanged.
function SameData({ base, items }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono" data-testid="safety-same-data">
      {items.map(([id, label]) => <Link key={id} to={tabHref({ mode: 'path', base, id, defaultId: 'guard' })} className="text-cyan-300 hover:underline">Open the same data as {label} →</Link>)}
    </div>
  )
}

const withLinks = (body, base, items) => <div className="space-y-3">{body}<SameData base={base} items={items} /></div>

const tabsFor = (base) => [
  { id: 'guard', label: 'Guard', element: withLinks(<Guard />, base, [['alerts', 'the Alerts delivery log'], ['security', 'Security guardrail events']]), capability: tabCapability('guard', 'guard'), orgWide: true },
  { id: 'security', label: 'Security', element: withLinks(<Security />, base, [['guard', 'Guard firings']]), capability: tabCapability('guard', 'security'), orgWide: true },
  { id: 'alerts', label: 'Alerts', element: withLinks(<Alerts />, base, [['guard', 'Guard firings']]), capability: tabCapability('guard', 'alerts'), orgWide: true },
  { id: 'tools', label: 'Tool decisions', element: <ToolDecisions />, capability: tabCapability('guard', 'tools'), orgWide: true, leveled: true },
  { id: 'attachments', label: 'Attachments', element: <Attachments />, capability: tabCapability('guard', 'attachments'), orgWide: true, leveled: true },
  // Approvals shows only what the server allows per scope (an approver with a namespace grant can open it), so it is not org-wide
  { id: 'approvals', label: 'Approvals', element: <Approvals />, capability: tabCapability('guard', 'approvals') },
]

function Headline({ base }) {
  const excluded = useExcludedMap()
  const guardOn = !tabCapability('guard', 'guard').some(id => isExcluded(excluded, id))
  const alertsOn = !tabCapability('guard', 'alerts').some(id => isExcluded(excluded, id))
  const gate = useOrgRead()
  const limited = gate === 'limited'
  const [r] = useLoad(() => (gate !== 'ok' ? Promise.resolve(null) : fetchJson('/api/rules/analytics?range=7d').catch(() => REFUSED)), [gate])
  const h = limited ? LIMITED_HEADLINE : safetyHeadline(r.data, gate === 'wait' || r.loading)
  return (
    <div className="space-y-1">
    <HubHeadline testid="safety-headline" base={base} defaultTab="guard" text={h.text} tone={h.tone}
      actions={[...(guardOn ? [{ label: 'Edit a rule or resume a stopped run', tab: 'guard' }] : []), ...(alertsOn ? [{ label: 'Check alert delivery', tab: 'alerts' }] : [])]}
      seeAlso={[{ label: 'Change log (who changed a rule)', to: '/settings/audit/changes' }]} />
      <TabWhyDo base={base} analytics={limited ? null : r.data} />
    </div>
  )
}

// the open tab's Why and its one action (plan 2026-11-08 slice S5, Appendix A): the linked rule (?rule=) or the rule that
// fired most in the analytics the headline already read; the linked tool (?tool=)
function TabWhyDo({ base, analytics }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const tab = tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || 'guard'
  const linked = paramRule(loc.search)
  const rule = linked ? { id: linked, name: linked } : topRuleOf(analytics)
  const a = guardTabAction(tab, { role, rule, tool: paramTool(loc.search) })
  if (!a) return null
  return <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} entity={a.entity || null} />
}

export default function SafetyHub() {
  const ws = useWsTo()
  const base = ws('/guard')
  return <PageTabs base={base} tabs={tabsFor(base)} mode="path" defaultTab="guard" testid="safety-hub" heading={<h1 className="text-lg font-bold text-white">Safety</h1>} header={<div className="space-y-2"><ViewLevelSwitcher page="guard" /><FirstRunEmpty page="safety"><Headline base={base} /></FirstRunEmpty></div>} />
}
