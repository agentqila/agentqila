import React from 'react'
import HubHeadline from '../ds/HubHeadline'
import WhyDo from '../ds/WhyDo'
import EntityLink from '../ds/EntityLink'
import { runsHeadline } from '../../ds/hubHeadlines'
import { runsTabStory, RUNS_TAB_ACTION } from '../../ds/runsStory'
import { scopeUrl, runScope } from '../../ds/scope'

/* The Runs hub's story (plan 2026-11-08 slice S2): the open tab's headline from the 24-hour runs read (ds/runsStory.js;
   the hub headline when the tab has none of its own), the tab's Why with its one action, and the run the action opens.
   Props: tab, r (useLoad state of GET /api/runs?since=24h), runsOn (ui:runs not excluded), base, heatmapOn. */
export default function RunsStory({ tab = 'list', r, runsOn = true, base, heatmapOn = true, period = '24 hours' }) {
  const hub = runsOn ? runsHeadline(r.data, r.loading) : { text: 'Runs are excluded by policy, so no count is shown here.', tone: 'plain', worst: '' }
  const s = runsOn ? runsTabStory(tab, r.data) : null
  const runs = r.data && Array.isArray(r.data.runs) ? r.data.runs : []
  const newest = runs.find((x) => x && x.run_id && !x.parent_run_id) || null
  let entity = s && s.entity ? s.entity : null
  let to = s && s.to ? s.to : ''
  if (!entity && !to && newest) {
    if (tab === 'lineage') to = scopeUrl('/runs/lineage', runScope(newest.run_id))
    else if (tab === 'list' && hub.worst) entity = { kind: 'run', id: hub.worst }
    else if (tab !== 'heatmap' && tab !== 'list') entity = { kind: 'run', id: newest.run_id }
  }
  const label = RUNS_TAB_ACTION[tab] || RUNS_TAB_ACTION.list
  const action = entity || to ? { label, to } : null
  return (
    <div className="space-y-1" data-testid="runs-story" data-tab={tab}>
      <HubHeadline testid="runs-headline" base={base} defaultTab="list" text={(s ? s.text : hub.text).replaceAll('24 hours', period)} tone={s ? s.tone : hub.tone}
        actions={heatmapOn && tab !== 'heatmap' ? [{ label: 'See the heatmap', tab: 'heatmap' }] : []} seeAlso={[{ label: 'Incidents', to: '/incidents' }]} />
      <WhyDo action={action} entity={entity} healthy={!action} />
      {entity ? <div className="cc-text-meta text-gray-500">{tab === 'list' ? 'worst run' : 'run'} <EntityLink kind={entity.kind} id={entity.id} /></div> : null}
    </div>
  )
}
