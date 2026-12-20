import React from 'react'
import FirstRunEmpty from '../../components/ds/FirstRunEmpty'
import ViewLevelSwitcher from '../../components/ds/ViewLevelSwitcher'
import { tabCapability } from '../../ds/hubTabs'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import WhyDo from '../../components/ds/WhyDo'
import { qualityTabAction } from '../../ds/qualityStory'
import { tabFromLocation } from '../../ds/pageTabs'
import { useLocation } from 'react-router-dom'
import EvalScope from '../../components/EvalScope'
import { useWsTo } from '../../components/ds/useHubBase'
import { useStore } from '../../store'
import { QUALITY_HEADLINE } from '../../ds/hubHeadlines'
import { OVERVIEW_URL, overviewHeadline } from '../../ds/evalOverview'
import Evaluation from '../Evaluation'
import Quality from '../Quality'
import Reliability from '../Reliability'
import ClientFilter from '../../components/ClientFilter'
import useClientSelection from '../../components/useClientSelection'
import EvalProduction from '../../components/EvalProduction'
import EvalAgentic from '../../components/EvalAgentic'
import QualityTrends from '../../components/ds/QualityTrends'
import EvalCalibration from '../../components/EvalCalibration'
import QualityDashboard from '../../components/QualityDashboard'
import { groupOf } from '../../ds/qualityDashboard'
import { useEvalGet } from '../../components/evalUi'
import JudgesPage from '../../components/judges/JudgesPage'
import RulesPage from '../../components/judges/RulesPage'
import CollectionsPage from '../../components/judges/CollectionsPage'
import JudgeLogPage from '../../components/judges/JudgeLogPage'
import { JUDGE_TABS } from '../../components/judges/judgesTabs'
import { flagOn } from '../../components/judges/judgesLogic'

// Plan 2026-11-12-quality-dashboard: the observed Dashboard is the first tab and the default (bare /quality). Quality keeps what is observed
// in live traffic (Dashboard, Reliability, Checks; Results is the Dashboard's body). Offline evaluation is its own page (OfflineEvalHub).
export const DEFAULT_TAB = 'dashboard'

// Outcome evaluation sections (docs/eval.md "Dashboard mount points"): mounted inside the existing tabs, no new tab.
// Results: judged production quality below the existing Evaluation page, filtered by the hub's client chips (one day).
function Results() {
  const sel = useClientSelection(1)
  return (
    <>
      <Evaluation />
      <EvalScope>
        <EvalAgentic />
        <QualityTrends />
        <EvalProduction clients={sel.selected} onClientsChange={sel.setSelected}
        filterSlot={<ClientFilter list={sel.list} selected={sel.selected} onChange={sel.setSelected} announce={false} groupLabel="Filter judged quality by client" />} />
      </EvalScope>
    </>
  )
}

export const tabsFor = (base, overview, judges = false) => [
  // Observed: the dashboard of real runs (the default tab), the same capability ids as Results
  { id: 'dashboard', label: 'Dashboard', element: <><QualityDashboard base={base} overview={overview} /><Results /></>, capability: tabCapability('quality', 'dashboard'), orgWide: true, leveled: true },
  { id: 'reliability', label: 'Reliability', element: <Reliability />, capability: tabCapability('quality', 'reliability'), orgWide: true },
  { id: 'checks', label: 'Checks', element: <><Quality /><EvalScope><EvalCalibration /></EvalScope></>, capability: tabCapability('quality', 'checks'), orgWide: true },
  // Offline evaluation (Evaluation, probes, datasets, review, compare setups, compare runs) is its own page: pages/hubs/OfflineEvalHub.jsx
].map((t) => ({ ...t, group: groupOf(t.id) }))
  // Judges, Rules, Collections, Judge log: only with the judges_rules flag on; nothing above is removed or reordered
  .concat(judges ? JUDGE_TABS.map((t) => ({ ...t, element: ({ judges: <JudgesPage />, rules: <RulesPage />, collections: <CollectionsPage />, 'judge-log': <JudgeLogPage /> })[t.id] })) : [])

// the open tab's Why and its one action (plan 2026-11-08 slice S6, Appendix A)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const a = qualityTabAction(tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || DEFAULT_TAB, { role })
  return a ? <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} /> : null
}

export default function QualityHub() {
  const ws = useWsTo()
  const judges = flagOn(useStore((s) => s.catalogContext))
  const base = ws('/quality')
  // One read of the overview (counts only; the server caches it 15 s) feeds the headline and the Dashboard. Not asked when
  // the capability behind it (ui:evaluation) is excluded: the headline then keeps its static sentence.
  const excluded = useExcludedMap()
  const off = tabCapability('quality', 'dashboard').some(id => isExcluded(excluded, id))
  const overview = useEvalGet(off ? null : OVERVIEW_URL)
  const h = off ? QUALITY_HEADLINE : overviewHeadline(overview)
  const header = (
    <div className="space-y-1">
    <ViewLevelSwitcher page="quality" />
    <FirstRunEmpty page="quality"><HubHeadline testid="quality-headline" base={base} defaultTab={DEFAULT_TAB} text={h.text} tone={h.tone}
      seeAlso={[{ label: 'Offline evaluation', to: '/offline-eval' }, { label: 'Safety', to: '/guard' }]} /></FirstRunEmpty>
      <TabWhyDo base={base} />
    </div>
  )
  return <PageTabs base={base} tabs={tabsFor(base, overview, judges)} mode="path" defaultTab={DEFAULT_TAB} testid="quality-hub" heading={<h1 className="text-lg font-bold text-white">Quality</h1>} header={header} />
}
