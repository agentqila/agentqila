import React, { useState } from 'react'
import { TIMELINE_ORDERS, loadOrder, saveOrder } from '../../runsShared'

/* The viewer's timeline order (newest/oldest first), remembered in localStorage when it is available. */
export function useTimelineOrder() {
  const [order, setOrder] = useState(() => loadOrder())
  const choose = (o) => { setOrder(o); saveOrder(o) }
  return [order, choose]
}

export default function OrderToggle({ order, onChange }) {
  return (
    <div className="flex gap-1" role="group" aria-label="Timeline order">
      {TIMELINE_ORDERS.map((o) => (
        <button key={o.id} onClick={() => onChange(o.id)} aria-pressed={order === o.id}
          className={`px-2 py-0.5 text-[11px] font-mono rounded ${order === o.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>
          {o.label}
        </button>
      ))}
    </div>
  )
}
