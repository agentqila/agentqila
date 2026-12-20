import React, { useId, useState } from 'react'
import { Link } from 'react-router-dom'
import HoverTip from './HoverTip'
import NavIcon from '../NavIcon'
import { Pill } from './Wf'
import { stepTip, firstOpenStep } from '../../ds/adminSetup'

const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-300 rounded'
const STATE_TONE = { done: 'ok', todo: 'warn', attention: 'bad' }
const RING = { done: 'border-emerald-400 text-emerald-300', attention: 'border-red-400 text-red-300', todo: 'border-amber-400/70 text-gray-200' }

/** A named dependency or feed: a link when the viewer has that console page, plain text otherwise. */
function Ref({ r }) {
  return r.to ? <Link to={r.to} className={`text-cyan-300 hover:underline ${FOCUS}`}>{r.label}</Link> : <span className="text-gray-300">{r.label}</span>
}
const Refs = ({ items }) => items.map((r, i) => <span key={`${r.label}-${i}`}>{i ? ', ' : ''}<Ref r={r} /></span>)

/**
 * A vertical stepper on the left (icon circle + number + short label per step, joined by a vertical line) and the selected step's detail on the
 * right; on a narrow screen the detail stacks below a compact list. Each step has a tooltip (hover and keyboard focus), aria-current on the
 * selected step and an aria-label with the full title, what it unlocks, its pages and its state. Arrow Up/Down (and Left/Right) move between steps.
 */
export default function GuideStepper({ steps, testid = 'admin-guide-stepper', ariaLabel = 'Setup order of the Admin console' }) {
  const [picked, setPicked] = useState(null)
  const panelId = useId()
  const cur = steps.find(s => s.id === picked) || steps.find(s => s.id === firstOpenStep(steps)) || steps[0]
  if (!steps.length) return null
  const move = (e, i) => {
    const d = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 0
    if (!d) return
    e.preventDefault()
    const next = steps[(i + d + steps.length) % steps.length]
    setPicked(next.id)
    const el = e.currentTarget.closest('ol').querySelector(`[data-step="${next.id}"]`)
    if (el) el.focus()
  }
  return (
    <div className="flex flex-col md:flex-row md:items-start gap-3 md:gap-5" data-testid={testid} data-layout="vertical">
      <ol className="flex flex-col gap-0.5 md:w-60 md:shrink-0" aria-label={ariaLabel} data-testid="admin-guide-steps">
        {steps.map((s, i) => {
          const tip = stepTip(s)
          const kind = s.state ? s.state.kind : 'todo'
          const on = cur && s.id === cur.id
          return (
            <li key={s.id} className="relative min-w-0" data-testid={`admin-step-${s.id}`}>
              {i < steps.length - 1 ? <span aria-hidden="true" className="absolute bg-white/15 left-[1.15rem] top-10 bottom-[-0.25rem] w-px" /> : null}
              <HoverTip align="left" className="w-full" testid={`admin-step-tip-${s.id}`}
                tip={<span className="block max-w-[18rem] space-y-0.5"><b className="block">{tip.title}</b><span className="block">{tip.state}</span><span className="block">Unlocks: {tip.unlocks}</span><span className="block">Pages: {tip.pages.join(', ')}</span></span>}>
                <button type="button" data-step={s.id} onClick={() => setPicked(s.id)} onKeyDown={e => move(e, i)} aria-label={tip.label} aria-current={on ? 'step' : undefined} aria-expanded={on} aria-controls={panelId}
                  data-testid={`admin-guide-chip-${s.id}`}
                  className={`relative flex items-center gap-2 w-full px-1 py-1 text-left rounded ${on ? 'bg-white/5' : ''} ${FOCUS}`}>
                  <span className={`relative shrink-0 inline-flex items-center justify-center w-9 h-9 rounded-full border-2 bg-black/30 ${RING[kind] || RING.todo} ${on ? 'ring-2 ring-cyan-300' : ''}`}>
                    <span className="[&_svg]:w-[18px] [&_svg]:h-[18px]"><NavIcon code={s.icon} /></span>
                    {kind === 'done' ? <span aria-hidden="true" className="absolute -right-1 -bottom-1 w-4 h-4 rounded-full bg-emerald-500 cc-text-meta leading-4 text-center text-black font-bold">&#10003;</span> : null}
                  </span>
                  <span className={`text-xs min-w-0 ${on ? 'text-white font-bold' : 'text-gray-300 font-semibold'}`}><span className="text-cyan-300">{s.n}</span> {s.short}</span>
                </button>
              </HoverTip>
            </li>
          )
        })}
      </ol>
      {cur ? (
        <section id={panelId} className="glass-card p-4 space-y-3 flex-1 min-w-0" aria-live="polite" data-testid="admin-guide-panel" aria-label={`Step ${cur.n}: ${cur.title}`}>
          <div className="flex items-start justify-between gap-2">
            <h3 className="text-sm font-semibold text-white"><span className="text-cyan-300">{cur.n}.</span> {cur.title}</h3>
            {cur.state ? <Pill tone={STATE_TONE[cur.state.kind] || 'plain'} title="Read from what this install is doing now">{cur.state.text}</Pill> : null}
          </div>
          <p className="cc-text-meta text-gray-400">{cur.unlocks}</p>
          <ul className="grid gap-3 lg:grid-cols-2">
            {cur.pages.map(p => (
              <li key={p.key} className="space-y-0.5" data-testid={`admin-step-page-${p.key}`}>
                <Link to={p.to} className={`text-sm text-cyan-300 hover:underline ${FOCUS}`} data-testid="admin-guide-link">{p.label}</Link>
                {p.why ? <div className="cc-text-meta text-gray-400">{p.why}</div> : null}
                <div className="cc-text-meta text-gray-500">
                  <span>Needs: </span>{p.needs.length ? <Refs items={p.needs} /> : <span>nothing first</span>}
                  <span> · Feeds: </span>{p.feeds.length ? <Refs items={p.feeds} /> : <span>nothing yet</span>}
                </div>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  )
}
