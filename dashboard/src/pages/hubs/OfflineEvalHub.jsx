import React from 'react'
import { Link, useLocation } from 'react-router-dom'
import ViewLevelSwitcher from '../../components/ds/ViewLevelSwitcher'
import InfoTip from '../../components/ds/InfoTip'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import WhyDo from '../../components/ds/WhyDo'
import Collapsible from '../../components/ds/Collapsible'
import { useWsTo } from '../../components/ds/useHubBase'
import { tabCapability } from '../../ds/hubTabs'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { qualityTabAction } from '../../ds/qualityStory'
import { tabFromLocation, tabHref } from '../../ds/pageTabs'
import { QUALITY_HEADLINE } from '../../ds/hubHeadlines'
import { OVERVIEW_URL, overviewHeadline } from '../../ds/evalOverview'
import { useStore } from '../../store'
import ABTests from '../ABTests'
import ABCompare from '../ABCompare'
import Datasets from '../Datasets'
import EvalDatasets from '../../components/EvalDatasets'
import EvalCompare from '../../components/EvalCompare'
import EvalReview from '../../components/EvalReview'
import SafetyProbes from '../../components/SafetyProbes'
import RedTeamPanel from '../../components/RedTeamPanel'
import SimulationPanel from '../../components/SimulationPanel'
import EvalFrontDoor from '../../components/EvalFrontDoor'
import EvalScope from '../../components/EvalScope'
import { useEvalGet } from '../../components/evalUi'
import WorkbenchInvestigation from '../../components/WorkbenchInvestigation'

// Offline evaluation (own page since 2026-11-27; docs/superpowers/specs/2026-11-27-offline-evaluation-page.md). These were the
// 'Evaluate (offline)' tabs of the Quality hub: Evaluation (id 'overview', the front door), Safety probes, Datasets, Review, Compare
// setups (owns the ONE quality harness) and Compare runs. Bodies are the existing components, mounted unchanged. Quality keeps only
// what is observed in live traffic.
export const DEFAULT_TAB = 'overview'

// The A/B Compare sections sit collapsed under Compare setups, and each of the two tabs links to the other ("Open the same data as ...").
function OtherTab({ base, id, label, testid }) {
  return <Link to={tabHref({ mode: 'path', base, id, defaultId: DEFAULT_TAB })} className="text-xs font-mono text-cyan-300 hover:underline" data-testid={testid}>Open the same data as {label} →</Link>
}

function CompareSetups({ base }) {
  return (
    <div className="space-y-4">
      <ABTests />
      <EvalScope><EvalCompare /></EvalScope>
      <WorkbenchInvestigation key={base} />
      <Collapsible title="Per-source token comparison" summary="from Compare runs: Per-Source Comparison, Token Comparison by Source" defaultOpen={false} testid="setups-per-source">
        <ABCompare harness={false} />
      </Collapsible>
      <OtherTab base={base} id="runs" label="Compare runs" testid="setups-to-runs" />
    </div>
  )
}

function CompareRuns({ base }) {
  return (
    <div className="space-y-4">
      <p className="cc-text-meta font-mono text-gray-500" data-testid="runs-harness-note">Quality harness: on Compare setups <InfoTip label="About the quality harness">The quality harness (Run a quality check, Review answers) is on Compare setups, so it exists once.</InfoTip></p>
      <ABCompare harness={false} />
      <OtherTab base={base} id="setups" label="Compare setups" testid="runs-to-setups" />
    </div>
  )
}

export const tabsFor = (base, overview) => [
  // the front door of outcome evaluation keeps its id 'overview' (/offline-eval/overview); workspace figures only
  { id: 'overview', label: 'Evaluation', element: <EvalFrontDoor read={overview} base={base} />, capability: tabCapability('offline-eval', 'overview'), orgWide: false },
  { id: 'probes', label: 'Safety probes', element: <><EvalScope><SafetyProbes /></EvalScope><Collapsible title="Red team" summary="jailbreak and leak probes" defaultOpen={false} testid="redteam-section"><RedTeamPanel /></Collapsible><Collapsible title="Simulations" summary="scripted multi-turn chats" defaultOpen={false} testid="simulation-section"><SimulationPanel /></Collapsible></>, capability: tabCapability('offline-eval', 'probes'), orgWide: true },
  { id: 'datasets', label: 'Datasets', element: <><Datasets /><EvalScope><EvalDatasets /></EvalScope></>, capability: tabCapability('offline-eval', 'datasets'), orgWide: true },
  { id: 'review', label: 'Review', element: <EvalScope><EvalReview /></EvalScope>, capability: tabCapability('offline-eval', 'review'), orgWide: false },
  { id: 'setups', label: 'Compare setups', element: <CompareSetups base={base} />, capability: tabCapability('offline-eval', 'setups'), orgWide: true },
  { id: 'runs', label: 'Compare runs', element: <CompareRuns base={base} />, capability: tabCapability('offline-eval', 'runs'), orgWide: true },
]

// the open tab's Why and its one action (plan 2026-11-08 slice S6, Appendix A)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const a = qualityTabAction(tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || DEFAULT_TAB, { role })
  return a ? <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} /> : null
}

export default function OfflineEvalHub() {
  const ws = useWsTo()
  const base = ws('/offline-eval')
  // One read of the overview (counts only; the server caches it 15 s) feeds the headline and the Evaluation tab. Not asked when
  // the capability behind it (ui:evaluation) is excluded: the headline then keeps its static sentence.
  const excluded = useExcludedMap()
  const off = tabCapability('offline-eval', 'overview').some(id => isExcluded(excluded, id))
  const overview = useEvalGet(off ? null : OVERVIEW_URL)
  const h = off ? QUALITY_HEADLINE : overviewHeadline(overview)
  const header = (
    <div className="space-y-1">
      <ViewLevelSwitcher page="offline-eval" />
      <HubHeadline testid="offline-eval-headline" base={base} defaultTab={DEFAULT_TAB} text={h.text} tone={h.tone}
        seeAlso={[{ label: 'Quality (observed in live traffic)', to: '/quality' }, { label: 'Guard', to: '/guard' }]} />
      <TabWhyDo base={base} />
    </div>
  )
  return <PageTabs base={base} tabs={tabsFor(base, overview)} mode="path" defaultTab={DEFAULT_TAB} testid="offline-eval-hub" heading={<h1 className="text-lg font-bold text-white">Offline evaluation</h1>} header={header} />
}
