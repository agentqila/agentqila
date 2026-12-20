import React from 'react'
import { usePlannedShown } from '../../ds/capture/usePlanned'

const TONES = {
  danger: 'border-red-500/30 bg-red-500/10 text-red-200 hover:bg-red-500/20',
  primary: 'border-cyan-500/30 bg-cyan-500/15 text-cyan-200 hover:bg-cyan-500/25',
  plain: 'border-white/10 bg-white/5 text-gray-200 hover:bg-white/10',
}

/* An action button. `reason` set -> the button is disabled (aria-disabled + title) and the reason is printed next to it
   as text (never only a tooltip, never colour only). Without `reason` it is a normal button calling onClick.
   Props: label, reason (string), planned (not built: hidden by default), onClick, tone ('danger'|'primary'|'plain'), testid, block (reason on its own line). */
export default function DisabledAction({ label, reason = '', onClick, tone = 'plain', testid, block = false, planned = false }) {
  const shown = usePlannedShown()
  if (planned && !shown) return null   // the feature is not built: hidden unless Show planned features is on
  const off = !!reason
  return (
    <span className={block ? 'block' : 'inline-flex flex-wrap items-center gap-2'}>
      <button type="button" aria-disabled={off ? 'true' : undefined} title={off ? reason : undefined} data-testid={testid}
        onClick={off ? (e) => e.preventDefault() : onClick}
        className={`px-3 py-1.5 rounded border text-xs font-mono ${off ? 'border-white/5 bg-white/[0.03] text-gray-600 cursor-not-allowed' : TONES[tone] || TONES.plain}`}>
        {label}
      </button>
      {off ? <span className={`text-[10px] font-mono text-gray-500 ${block ? 'block mt-1' : ''}`} data-testid={testid ? `${testid}-reason` : undefined}>Not available: {reason}</span> : null}
    </span>
  )
}
