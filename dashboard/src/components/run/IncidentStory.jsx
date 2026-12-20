import React from 'react'
import PageStory from '../ds/PageStory'
import WhyDo from '../ds/WhyDo'
import RunPath from '../ds/RunPath'
import { ancestryHops } from '../../ds/runPath'
import { incidentStory, incidentTabAction } from '../../ds/incidentStory'

// a sentence, not a capture id: passed as a constant so the capture registry scan does not read it as one
const NO_INCIDENT_STORY = 'The flagged run has recorded no cost or duration yet.'
import { shortId } from '../../ds/scopeSearch'

/* The story strip of an incident detail (plan 2026-11-08 slice S7): the flagged run's path to its root (RunPath), its
   headline (PageStory: the run's own figures, no invented measure or baseline) and the page's Why with one action (open the
   flagged run's warnings). Props: runId (the flagged run, '' when none), data (GET /api/runs/{id} or null), runs
   (ancestry, useAncestry), loading. */
export default function IncidentStory({ runId = '', data = null, runs = {}, loading = false }) {
  const run = data && data.run
  const hops = run ? ancestryHops({ kind: 'run', id: runId }, { ...runs, [runId]: { ...(runs[runId] || {}), id: runId, parent_run_id: run.parent_run_id || null, session_id: run.session_id || '', workspace: run.workspace_id || '' } }) : []
  const root = hops.find((h) => h.kind === 'run')
  const a = incidentTabAction('detail', { run: runId })
  return (
    <div className="space-y-2" data-testid="incident-story">
      {hops.length > 1 ? <RunPath hops={hops} /> : null}
      {runId ? <PageStory data={run ? data : null} loading={loading && !data} story={(d) => incidentStory(d, { rootLabel: root ? shortId(root.id) : '' })}
        noData={NO_INCIDENT_STORY} /> : null}
      <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} entity={a.entity || null} />
    </div>
  )
}
