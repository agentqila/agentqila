import React from 'react'
import PageTabs from '../../components/ds/PageTabs'
import InfoTip from '../../components/ds/InfoTip'
import { useWsTo } from '../../components/ds/useHubBase'
import { tabCapability } from '../../ds/hubTabs'
import { PAGE_WHY } from '../../ds/pageWhy'
import OverviewSwitch from '../../components/ds/widgets/OverviewSwitch'
import Insights from '../Insights'

// Overview (plan cluster C4): Today (the Overview page, unchanged, default) and Suggestions (the whole Insights page, unchanged),
// at `/` and `/#suggestions` (hash mode, so `/` stays the Overview URL). `/insights` redirects to `/#suggestions`. The Suggestions
// tab keeps the Insights (i) text, since a hash tab has no path of its own. No headline is added above Today: the existing
// attention list is the story (plan).
function Suggestions() {
  const why = PAGE_WHY['/insights']
  return (
    <div className="space-y-3">
      {why ? <div className="text-[11px] font-mono text-gray-500" data-testid="suggestions-why">About this tab <InfoTip label="Why this tab">{why.why} {why.when}</InfoTip></div> : null}
      <Insights />
    </div>
  )
}

const tabs = [
  { id: 'today', label: 'Today', element: <OverviewSwitch /> },
  { id: 'suggestions', label: 'Suggestions', element: <Suggestions />, capability: tabCapability('#overview', 'suggestions'), orgWide: true },
]

export default function OverviewHub() {
  const ws = useWsTo()
  return <PageTabs base={ws('/')} tabs={tabs} mode="hash" defaultTab="today" testid="overview-hub" heading={<h1 className="text-lg font-bold text-white">Overview</h1>} />
}
