import React from 'react'
import { useStore } from '../../store'
import { LIVE_DOT, LIVE_TOOLTIP, liveLabel, liveState } from '../../ds/status'
import { liveAria } from '../../ds/topBar'
import HoverTip from './HoverTip'

// Shape per state (ds/topBar.js LIVE_SHAPE) so colour is never the only carrier: filled dot, hollow ring, square.
const SHAPE = {
  connected: 'w-2 h-2 rounded-full bg-emerald-400',
  reconnecting: 'w-2.5 h-2.5 rounded-full border-2 border-amber-400 bg-transparent',
  disconnected: 'w-2 h-2 rounded-[1px] bg-red-400',
}

/* The shell's connection indicator: 'Live updates: connected | reconnecting | disconnected'. It is the live event stream
   to THIS PAGE only (not proxy, enforcement or recording health: the platform strip says those separately).
   Announced politely when it changes (aria-live polite, never assertive).
   compact: icon only (the top bar); the state text stays in the live region for screen readers and in the tooltip. */
export default function LiveUpdates({ glow = false, className = '', compact = false }) {
  const connected = useStore(s => s.connected)
  const ever = useStore(s => s.everConnected)
  const st = liveState(connected, ever)
  if (compact) {
    return (
      <HoverTip tip={<><div className="font-semibold">{liveLabel(connected, ever)}</div><div>{LIVE_TOOLTIP}</div></>}>
        <span role="img" tabIndex={0} aria-label={liveAria(st)} data-testid="live-updates" data-state={st}
          className={`flex items-center justify-center w-6 h-6 rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${className}`}>
          <span aria-hidden="true" className={`${SHAPE[st]} ${glow && connected ? 'shadow-[0_0_6px_rgba(52,211,153,0.5)]' : ''}`} />
        </span>
        <span role="status" aria-live="polite" className="sr-only">{liveLabel(connected, ever)}</span>
      </HoverTip>
    )
  }
  return (
    <div className={`flex items-center gap-1.5 ${className}`} title={LIVE_TOOLTIP} data-testid="live-updates" data-state={st}>
      <span aria-hidden="true" className={`w-1.5 h-1.5 rounded-full ${LIVE_DOT[st]} ${glow && connected ? 'shadow-[0_0_6px_rgba(52,211,153,0.5)]' : ''}`} />
      <span role="status" aria-live="polite" className="text-[11px] text-gray-500 font-mono">{liveLabel(connected, ever)}</span>
    </div>
  )
}
