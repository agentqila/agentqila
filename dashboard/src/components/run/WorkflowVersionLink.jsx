import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { fetchJson } from '../../runsShared'
import { versionHref } from '../../ds/workflowCapture'

/* "Workflow version" link of a run (auto workflow capture slice 3): the captured version(s) this run used.
   Nothing is shown when the run has no link, the reader lacks access, or storage is unavailable. `initial` (tests). */
export function WorkflowVersionLinks({ versions }) {
  if (!versions || !versions.length) return null
  return (
    <span className="cc-text-meta font-mono" data-testid="run-workflow-version">
      {versions.map((v, i) => (
        <React.Fragment key={v.version_id}>
          {i ? ' · ' : null}
          <Link to={versionHref(v)} className="text-cyan-300 hover:underline"
            title="The agent definition this run used, as captured by the proxy: a reproduction, not an exact replay">
            Workflow version {v.ordinal} →
          </Link>
        </React.Fragment>
      ))}
    </span>
  )
}

export default function WorkflowVersionLink({ runId, initial = null }) {
  const [state, setState] = useState({ runId: initial ? runId : null, versions: initial || [] })
  useEffect(() => {
    if (initial) return
    let dead = false
    fetchJson(`/api/workbench/runs/${runId}/workflow-version`)
      .then((d) => { if (!dead) setState({ runId, versions: (d && d.versions) || [] }) })
      .catch(() => { if (!dead) setState({ runId, versions: [] }) })
    return () => { dead = true }
  }, [runId, initial])
  return <WorkflowVersionLinks versions={state.runId === runId ? state.versions : []} />
}
