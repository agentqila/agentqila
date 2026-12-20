import React from 'react'

import PageStory from '../ds/PageStory'
import WhyDo from '../ds/WhyDo'
import EntityLink from '../ds/EntityLink'
import RunPath from '../ds/RunPath'
import { ancestryHops } from '../../ds/runPath'
import { runStory, RUN_TAB_WHY, runAction } from '../../ds/runStory'
import { pageWhy } from '../../ds/pageWhy'
// PageStory empty text: plain words, passed as a constant so the capture-register scan does not read it as a register id
const NO_STORY_TEXT = 'This run has recorded no cost or duration yet.'
import { shortId } from '../../ds/scopeSearch'

/* The story strip of the run page (plan 2026-11-08 slice S1): where this run comes from (RunPath, root first), its
   header entities as links (parent, session, client, model), the headline of the open tab (PageStory) and why it matters
   with the one action (WhyDo). Props: runId, data (GET /api/runs/{id}), tab, runs ({id: run} ancestry, useAncestry),
   canWrite (Replay needs write). */
export default function RunStoryHeader({ runId, data, tab = 'overview', runs = {}, canWrite = true }) {
  const run = data && data.run
  const hops = run ? ancestryHops({ kind: 'run', id: runId }, { ...runs, [runId]: { ...(runs[runId] || {}), id: runId, parent_run_id: run.parent_run_id || null, session_id: run.session_id || '', workspace: run.workspace_id || (runs[runId] || {}).workspace || '' } }) : []
  const root = hops.find((h) => h.kind === 'run')
  const story = (d) => runStory(tab, d, { rootLabel: root ? shortId(root.id) : '' })
  const a = runAction(runId, { canWrite })
  const page = pageWhy(`/runs/${runId}`) || {}
  const why = tab === 'overview' ? [page.why, page.when].filter(Boolean).join(' ') : RUN_TAB_WHY[tab] || ''
  return (
    <div className="space-y-2" data-testid="run-story" data-tab={tab}>
      {hops.length > 1 ? <RunPath hops={hops} /> : null}
      {run ? (
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[11px] text-gray-500" data-testid="run-entities">
          {run.parent_run_id ? <span>parent <EntityLink kind="subagent" id={run.parent_run_id} /></span> : null}
          {run.session_id ? <span>Session ID <EntityLink kind="session" id={run.session_id} /></span> : null}
          {run.client ? <span>client <EntityLink kind="client" id={run.client} /></span> : null}
          {run.model ? <span>model <EntityLink kind="model" id={run.model} /></span> : null}
        </div>
      ) : null}
      <PageStory data={run ? data : null} loading={!data} story={story} noData={NO_STORY_TEXT} />
      <WhyDo why={why} action={a.action} allowed={a.allowed} perm={a.perm} />
    </div>
  )
}
