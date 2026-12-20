import React from 'react'
import PageStory from '../ds/PageStory'
import WhyDo from '../ds/WhyDo'
import RunPath from '../ds/RunPath'

// a sentence, not a capture id: passed as a constant so the capture registry scan does not read it as one
const NO_SPAN_STORY = 'This span was not found among the newest spans.'
import { spanStory, spanHops } from '../../ds/spanStory'

/* The story strip of a span page (plan 2026-11-08 slice S8): its run path, root first, so the root run is one click away
   (RunPath); its headline (name, duration, run); the Why of a span page and one action (open the root run). Props: spanId,
   span (the span read or null), runId (from ?run=, '' when unknown), runs (ancestry, useAncestry). */
export default function SpanStory({ spanId, span = null, runId = '', runs = {} }) {
  const hops = spanHops(spanId, runId, span && span.name, runs)
  const root = hops.find((h) => h.kind === 'run')
  return (
    <div className="space-y-2" data-testid="span-story">
      {hops.length > 1 ? <RunPath hops={hops} /> : null}
      <PageStory data={span} story={(d) => spanStory(d, runId)} noData={NO_SPAN_STORY} />
      <WhyDo why="One call in a run: what it did, how long it took, and the run it traces back to."
        action={root ? { label: 'Open the root run', to: '' } : { label: 'Find its run in the Runs list', to: '/runs' }}
        entity={root ? { kind: 'run', id: root.id } : null} />
    </div>
  )
}
