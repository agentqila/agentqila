import React, { useState } from 'react'
import EntityLink from './EntityLink'
import { copyText } from './CopyField'
import { runChip } from '../../ds/spanRun'

/* The run a span belongs to: "Run <first 8 chars>" linking to the run page (full id in the title), optionally with a copy
   button; "No run" (muted) when the span has none. Text is 12px (text-xs). */
export default function SpanRunChip({ runId, copy = false, ws }) {
  const c = runChip(runId)
  const [copied, setCopied] = useState('')
  if (!c.runId) return <span data-testid="span-run-id" data-run="" title={c.title} className="text-xs text-gray-500">{c.text}</span>
  const onCopy = async () => {
    setCopied((await copyText(c.runId)) ? 'Copied' : 'Select and copy')
    setTimeout(() => setCopied(''), 2000)
  }
  return (
    <span data-testid="span-run-id" data-run={c.runId} title={c.title} className="inline-flex items-center gap-1.5 text-xs">
      <EntityLink kind="run" id={c.runId} ws={ws} label={c.text} title={c.title}>{c.text}</EntityLink>
      {copy ? <button type="button" onClick={onCopy} aria-label="Copy run id" className="px-1.5 py-0.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-xs text-cyan-200">{copied || 'Copy'}</button> : null}
    </span>
  )
}
