import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { guideModel } from '../../ds/guide'
import InfoTip from './InfoTip'

/* Reading guide under a tile or section: one line 'Answers', one 'Watch for', one action.
   Props: answers (string) what the figure tells you; watch (string) when to worry; action ({label, to}) the one next step;
   healthy (bool) -> 'No action needed'; allowed (bool, default true) false -> action shown disabled; denyReason (string)
   why it is disabled (tooltip + text); perm (string) the privilege the action needs -> disabled with 'Needs <perm>
   privilege'; confirm (bool) the action is destructive (Stop, Reject): asks Confirm / Cancel first, then calls onConfirm
   (or follows action.to); className. */
export default function Guide(props) {
  const m = guideModel(props)
  const [step, setStep] = useState('idle')   // idle | asking | done
  return (
    <div className={`mt-1.5 space-y-0.5 cc-text-meta font-mono text-gray-400 ${props.className || ''}`} data-testid="guide" data-kind={m.kind}>
      {m.answers || m.watch ? (
        <InfoTip label="What this shows and what to watch for">
          {m.answers ? <div><span className="text-gray-400">Answers:</span> {m.answers}</div> : null}
          {m.watch ? <div className="mt-1"><span className="text-gray-400">Watch for:</span> {m.watch}</div> : null}
        </InfoTip>
      ) : null}
      {m.kind === 'none' ? <span className="ml-1 text-gray-400">No action needed</span> : null}
      {m.kind === 'action' ? <Link to={m.to} className="text-cyan-300 hover:underline">{m.label} →</Link> : null}
      {m.kind === 'confirm' && step === 'idle' ? <button type="button" onClick={() => setStep('asking')} className="text-cyan-300 hover:underline">{m.label}</button> : null}
      {m.kind === 'confirm' && step === 'asking' ? (
        <span className="flex flex-wrap items-center gap-2" role="alertdialog" aria-label={`Confirm ${m.label}`}>
          <span className="text-gray-300">{m.label}? This cannot be undone from here.</span>
          <button type="button" onClick={() => { setStep('done'); if (props.onConfirm) props.onConfirm() }} className="px-1.5 rounded border border-red-400/40 text-red-300 hover:bg-red-500/10">Confirm</button>
          <button type="button" onClick={() => setStep('idle')} className="px-1.5 rounded border border-white/15 text-gray-300 hover:text-white">Cancel</button>
        </span>
      ) : null}
      {m.kind === 'confirm' && step === 'done' ? <div className="text-gray-300">Done: {m.label}</div> : null}
      {m.kind === 'denied' ? (
        <span className="flex flex-wrap items-center gap-2">
          <button type="button" disabled aria-disabled="true" title={m.reason} className="text-gray-500 cursor-not-allowed">{m.label}</button>
          <span className="text-gray-400">{/^Needs /.test(m.reason) ? m.reason : `Not available: ${m.reason}`}</span>
        </span>
      ) : null}
    </div>
  )
}
