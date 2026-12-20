import React, { useEffect, useMemo } from 'react'
import FirstRunEmpty from '../../components/ds/FirstRunEmpty'
import { useLocation, useNavigate } from 'react-router-dom'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import WhyDo from '../../components/ds/WhyDo'
import { costTabAction, paramAgent } from '../../ds/costStory'
import { useStore } from '../../store'
import { useWsTo, useOrgRead } from '../../components/ds/useHubBase'
import { sharedJson, hourAlignedSince } from '../../ds/sharedRead'
import { readContextKey } from '../../api'
import useLoad from '../../components/ds/useLoad'
import { fetchJson } from '../../runsShared'
import ViewLevelSwitcher from '../../components/ds/ViewLevelSwitcher'
import { tabCapability } from '../../ds/hubTabs'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { costHeadline, REFUSED, LIMITED_HEADLINE } from '../../ds/hubHeadlines'
import { tabFromLocation, tabHref } from '../../ds/pageTabs'
import Compression from '../Compression'
import Budget from '../Budget'
import AgentAnalytics from '../AgentAnalytics'
import ModelsView from '../../components/models/ModelsView'
import DelegationSummary from '../../components/DelegationSummary'
import PromptEffectSection from '../../components/PromptEffectSection'
import FinSecOps from '../FinSecOps'
import CostDashboard from '../../components/ds/widgets/CostDashboard'
import ViewSwitch, { useView } from '../../components/ds/widgets/ViewSwitch'
import useWidgetFlag from '../../components/ds/widgets/useWidgetFlag'

// Cost and savings (plan cluster C4b), at /cost: Savings (the old Compression page, default), Limits (Budget), By agent (Agent
// analytics), By model (model analytics: table, detail, comparison, charts) and Combined view (FinSecOps, unchanged). Old URLs: /compression -> /cost/savings, /budget -> /cost/limits,
// /analytics -> /cost/agents, /finsecops -> /cost/combined.
//
// ANCHORS (drop-in points for later sections; the plan names #savings #limits #agents, planning adds #delegation and #prompts):
// a bare `/cost#<anchor>` opens the tab that owns the anchor (HASH_TAB below) and keeps the hash, so a link such as
// `/cost#delegation` lands on By agent. The By agent tab renders the planning sections DelegationSummary (`<section id="delegation">`) and PromptEffectSection
// (`<section id="prompts">`) after the Agent analytics body, always (also while Agent analytics loads or is empty), so the anchors scroll
// (testids delegation-summary / prompt-effect; release-2 replaced the empty slots).
export const HASH_TAB = { savings: 'savings', limits: 'limits', agents: 'agents', models: 'models', combined: 'combined', delegation: 'agents', prompts: 'agents' }

// Overview (the widget dashboard of Cost) is a tab of its own: the first tab and the default while the Dashboard view is chosen
// (CC_WIDGET_DASHBOARDS on, or a remembered choice); otherwise the last tab, and Savings stays the default.
const tabsFor = (dashboardFirst) => {
  const overview = { id: 'overview', label: 'Overview', element: <CostDashboard />, capability: tabCapability('cost', 'overview'), orgWide: true }
  return dashboardFirst ? [overview, ...classicTabs()] : [...classicTabs(), overview]
}
const classicTabs = () => [
  { id: 'savings', label: 'Savings', element: <Compression />, capability: tabCapability('cost', 'savings'), orgWide: true },
  { id: 'limits', label: 'Limits', element: <Budget />, capability: tabCapability('cost', 'limits'), orgWide: true },
  { id: 'agents', label: 'By agent', capability: tabCapability('cost', 'agents'), orgWide: true,
    element: <div className="space-y-4"><AgentAnalytics /><DelegationSummary /><PromptEffectSection /></div> },
  { id: 'models', label: 'By model', element: <ModelsView />, capability: tabCapability('cost', 'models') }, // workspace figures only: not an org-wide tab,
  { id: 'combined', label: 'Combined view', element: <FinSecOps />, capability: tabCapability('cost', 'combined'), orgWide: true },
]

function Headline({ base }) {
  const excluded = useExcludedMap()
  const limitsOn = !tabCapability('cost', 'limits').some(id => isExcluded(excluded, id))
  const agentsOn = !tabCapability('cost', 'agents').some(id => isExcluded(excluded, id))
  const gate = useOrgRead()
  const limited = gate === 'limited'
  // the same read as the Savings tab when it shows 30 days (one request: ds/sharedRead.js); a limited principal reads nothing org-wide
  const since = useMemo(() => hourAlignedSince(720), [])
  const [r] = useLoad(() => (gate !== 'ok' ? Promise.resolve(null) : sharedJson(`/api/overview?since=${encodeURIComponent(since)}`, fetchJson, readContextKey()).catch(() => REFUSED)), [since, gate])
  const h = limited ? LIMITED_HEADLINE : gate === 'wait' ? { text: 'Reading what compression saved', tone: 'plain' } : costHeadline(r.data, r.loading)
  return (
    <div className="space-y-1">
    <HubHeadline testid="cost-headline" base={base} defaultTab="savings" text={h.text} tone={h.tone}
      actions={[...(limitsOn ? [{ label: 'Set a limit', tab: 'limits' }] : []), ...(agentsOn ? [{ label: 'See cost by agent', tab: 'agents' }] : [])]}
      seeAlso={[{ label: 'Quality (does compression hurt quality?)', to: '/quality/checks' }]} />
      <TabWhyDo base={base} />
    </div>
  )
}

// the open tab's Why and its one action (plan 2026-11-08 slice S4, Appendix A)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const tab = tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || 'savings'
  const a = costTabAction(tab, { role, agent: paramAgent(loc.search) })
  if (!a) return null
  return <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} entity={a.entity || null} />
}

export default function CostHub() {
  const ws = useWsTo()
  const base = ws('/cost')
  const loc = useLocation()
  const navigate = useNavigate()
  const flag = useWidgetFlag()
  const [view, setView] = useView('cost', flag)
  const defaultTab = view === 'dashboard' ? 'overview' : 'savings'
  // a bare /cost#<anchor> opens the tab that owns the anchor
  useEffect(() => {
    const bare = tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) === ''
    const tab = HASH_TAB[(loc.hash || '').replace(/^#/, '')]
    if (bare && tab && tab !== defaultTab) navigate(`${tabHref({ mode: 'path', base, id: tab, defaultId: defaultTab, search: loc.search })}${loc.hash}`, { replace: true })
  }, [loc.pathname, loc.hash]) // eslint-disable-line react-hooks/exhaustive-deps
  // The header switch: Dashboard opens the Overview tab, Classic the Savings tab (the first tab of the page as it always was).
  const open = tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || defaultTab
  const choose = (v) => { setView(v); const id = v === 'dashboard' ? 'overview' : 'savings'; navigate(tabHref({ mode: 'path', base, id, defaultId: id, search: loc.search })) }
  const header = <div className="space-y-2"><ViewLevelSwitcher page="cost" /><div className="flex justify-end"><ViewSwitch page="cost" view={open === 'overview' ? 'dashboard' : 'classic'} onChange={choose} /></div><FirstRunEmpty page="cost"><Headline base={base} /></FirstRunEmpty></div>
  return <PageTabs base={base} tabs={tabsFor(view === 'dashboard')} mode="path" defaultTab={defaultTab} testid="cost-hub" heading={<h1 className="text-lg font-bold text-white">Cost</h1>} header={header} />
}
