import React, { useCallback, useEffect, useState } from 'react'
import './widgets.css'
import { readView, writeView } from '../../../ds/widgets'

/* The header switch "Widgets | Standard" (ids dashboard | classic) of Overview, Control Tower and Cost. Both views are always available; the
   instance flag (CC_WIDGET_DASHBOARDS) only picks the default, and the choice is remembered per browser and page.
   <ViewSwitch page view onChange /> is the control; useView(page, flagOn) holds the choice (localStorage, optional:
   a blocked store just means the default every time). Props: page ('overview' | 'control_tower' | 'cost'), view
   ('dashboard' | 'classic'), onChange(view). */
export default function ViewSwitch({ page, view, onChange }) {
  const opt = (id, label) => (
    <button type="button" key={id} aria-pressed={view === id} data-testid={`view-switch-${id}`} data-active={view === id ? 'yes' : 'no'}
      onClick={() => view !== id && onChange && onChange(id)}
      className={`px-2.5 py-1 text-xs font-mono border border-white/20 first:rounded-l last:rounded-r -ml-px first:ml-0 ${view === id ? 'cc-accent-on' : 'text-gray-300 hover:bg-white/10'}`}>{label}</button>
  )
  return (
    <div role="group" aria-label="View" data-testid="view-switch" data-page={page} className="inline-flex">
      {opt('dashboard', 'Widgets')}
      {opt('classic', 'Standard')}
    </div>
  )
}

/** [view, setView] for a page. `flagOn` = the CC_WIDGET_DASHBOARDS default (on: Dashboard, off: Classic). */
export function useView(page, flagOn) {
  const [view, setView] = useState(() => readView(page, !!flagOn))
  // The flag arrives after the first render (instance settings load): follow it until the user has chosen.
  const [chosen, setChosen] = useState(() => readView(page, !!flagOn) !== (flagOn ? 'dashboard' : 'classic'))
  useEffect(() => { if (!chosen) setView(readView(page, !!flagOn)) }, [page, flagOn, chosen])
  const choose = useCallback((v) => { setChosen(true); setView(v); writeView(page, v) }, [page])
  return [view, choose]
}
