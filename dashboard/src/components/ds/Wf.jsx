import React from 'react'
import Guide from './Guide'
import InfoTip from './InfoTip'
import { isLong, splitLead, VISIBLE_HINT_WORDS } from '../../ds/verbosity'
import { captureEntry } from '../../ds/capture/registry'
import { isPlanned } from '../../ds/capture/planned'
import { usePlannedShown } from '../../ds/capture/usePlanned'
import { useStore } from '../../store'

/** True for an admin (the manage privilege the wireframe asks for); the server still decides every write. */
export const useIsAdmin = () => useStore(s => s.user?.role === 'admin')
export const MANAGE_REASON = 'Needs the manage privilege (admin role)'

// Small building blocks shared by the wireframe-completeness pages. Nothing here invents a value: a missing fact is
// shown with <NoData id> (the reason and what would enable it come from ds/captureRegister.js).

/** "No data" with the reason and what would enable it in the tooltip. `compact` is kept for callers; the tooltip is the same. */
export function NoData({ id, compact = false, className = '' }) {
  const shown = usePlannedShown()
  if (isPlanned(id) && !shown) return null   // not built: only for someone who turned on Show planned features
  const e = captureEntry(id)
  const tip = `No data available. ${e.reason}. ${e.enable}`
  return <span className={`text-xs font-mono text-gray-500 cursor-help ${className}`} data-testid="no-data" data-capture-id={id} title={tip} aria-label={tip}>No data</span>
}

/** Inline cell form of NoData for tables: a short label, with the reason and capture text as the tooltip. */
export function NoCell({ id, label = 'No data' }) {
  const shown = usePlannedShown()
  if (isPlanned(id) && !shown) return null
  const e = captureEntry(id)
  return <span className="text-gray-500 cursor-help" title={`${e.reason}. ${e.enable}`} data-testid="no-data-cell" data-capture-id={id}>{label}</span>
}

/** A status word in a rounded pill. Never colour alone: the text carries the state. tone: ok | warn | bad | info | plain */
const TONES = {
  ok: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  warn: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  bad: 'bg-red-500/10 text-red-300 border-red-500/30',
  info: 'bg-sky-500/10 text-sky-300 border-sky-500/30',
  plain: 'bg-white/5 text-gray-300 border-white/10',
}
export function Pill({ children, tone = 'plain', title, dashed = false }) {
  return <span title={title} className={`inline-block px-2 py-0.5 rounded-full border text-[10px] font-mono ${TONES[tone] || TONES.plain} ${dashed ? 'border-dashed' : ''}`}>{children}</span>
}


/** A card with a title, optional hint (short: a line; long: an info tooltip) and a reading guide. */
export function Section({ title, hint, guide, testid, children, right }) {
  const longHint = isLong(hint, VISIBLE_HINT_WORDS)  // a short hint stays a meta line; a longer one is an InfoTip by the title
  return (
    <section className="glass-card p-4 space-y-2" data-testid={testid} aria-label={title}>
      <div className="flex items-start justify-between gap-2 flex-wrap">
        <div>
          <h3 className="text-sm font-bold text-white flex items-center gap-2">{title}{longHint ? <InfoTip label={`About ${title}`} testid="section-hint">{hint}</InfoTip> : null}</h3>
          {hint && !longHint ? <div className="text-[11px] text-gray-500 font-mono">{hint}</div> : null}
        </div>
        {right || null}
      </div>
      {guide ? <Guide {...guide} /> : null}
      {children}
    </section>
  )
}

/** A button that cannot act yet: shown, aria-disabled, with the reason as text and tooltip.
 *  `planned`: the feature behind it is not built, so a normal user does not see the button at all (Show planned features). */
export function DisabledAction({ label, reason, danger = false, planned = false }) {
  const shown = usePlannedShown()
  if (planned && !shown) return null
  return (
    <span className="inline-flex items-center gap-1 text-xs font-mono" data-testid="disabled-action">
      <button type="button" disabled aria-disabled="true" title={reason}
        className={`px-2.5 py-1 rounded border text-xs cursor-not-allowed opacity-60 ${danger ? 'border-red-500/30 text-red-300' : 'border-white/10 text-gray-300'}`}>{label}</button>
      <span className="text-[10px] text-gray-600">{reason}</span>
    </span>
  )
}

/** A row of toggle buttons (aria-pressed). options: [{id, label, disabled?, reason?}]. */
export function Seg({ label, value, options, onChange }) {
  return (
    <div className="flex items-center gap-2 flex-wrap" role="group" aria-label={label}>
      {label ? <span className="text-[11px] text-gray-500 font-mono">{label}</span> : null}
      {options.map(o => (
        <button key={o.id} type="button" aria-pressed={value === o.id} disabled={o.disabled} title={o.reason}
          onClick={() => onChange && onChange(o.id)}
          className={`px-2.5 py-1 text-xs font-mono rounded ${value === o.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'} ${o.disabled ? 'opacity-50 cursor-not-allowed' : ''}`}>{o.label}</button>
      ))}
    </div>
  )
}

export const TH = 'text-left font-normal py-1 pr-3 text-gray-500'
export const TD = 'py-1.5 pr-3 align-top'

/** Page heading with a one-line purpose (its first sentence; the rest of a long purpose is an InfoTip by the title). */
export function PageHead({ title, purpose, right, story = null }) {
  const [lead, rest] = splitLead(purpose)
  return (
    <div className="flex items-start justify-between flex-wrap gap-2">
      <div>
        <h1 className="text-lg font-bold text-white flex items-center gap-2">{title}{rest ? <InfoTip label={`About ${title}`} testid="page-purpose-more">{rest}</InfoTip> : null}{story}</h1>
        {lead ? <div className="text-[11px] text-gray-500 font-mono">{lead}</div> : null}
      </div>
      {right || null}
    </div>
  )
}
