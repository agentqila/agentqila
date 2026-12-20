import { useRef, useState } from 'react'
import { clientChips, chipAriaLabel, liveText, toggleClient, focusMove, capNote, allSelected } from '../ds/clientFilter'

/* Chips: "All" plus one per client (count = calls in the window). `selected` is [] for all. Shared by every page that
   narrows by client; the selection lives in the URL (see ds/clientFilter.js). `disabled` + `note` explain a filter the
   running core cannot honour. */
// `announce={false}` for a second row on the same page (one live region per page); `groupLabel` names the row.
export default function ClientFilter({ list, selected, onChange, disabled = false, note = '', announce = true, groupLabel = 'Filter by client' }) {
  const chips = clientChips(list, selected)
  const all = chips.map(c => c.client)
  const refs = useRef([])
  const [capMsg, setCapMsg] = useState('')
  const live = useRef(null)
  live.current = liveText(live.current, selected, list)  // changes only when the selection does, not on count polls
  const total = chips.reduce((s, c) => s + c.count, 0)
  const allOn = allSelected(list, selected)
  const items = [{ key: '__all', label: 'All', count: total, pressed: allOn, aria: `All clients, ${total} calls, ${allOn ? 'selected' : 'not selected'}`, hint: '' },
    ...chips.map(c => { const k = { ...c, pressed: !allOn && c.pressed }; return { key: 'c:' + c.client, label: c.label, count: c.count, pressed: k.pressed, aria: chipAriaLabel(k), hint: c.hint, client: c.client } })]

  const onKey = (e, i) => {
    const to = focusMove(e.key, i, items.length)
    if (to !== null) { e.preventDefault(); refs.current[to]?.focus() }  // Space and Enter: the native button click
  }
  const pick = it => { if (disabled) return; setCapMsg(it.client === undefined ? '' : capNote(selected, it.client)); onChange(it.client === undefined ? [] : toggleClient(selected, it.client, all)) }

  return (
    <div>
      <div role="group" aria-label={groupLabel} className="flex flex-wrap gap-2">
        {items.map((it, i) => (
          <button key={it.key} type="button" ref={el => { refs.current[i] = el }} aria-disabled={disabled || undefined}
            aria-pressed={it.pressed} aria-label={it.aria} title={it.hint || undefined}
            onClick={() => pick(it)} onKeyDown={e => onKey(e, i)}
            className={`min-h-[44px] px-3 rounded-lg border text-xs font-mono inline-flex items-center gap-2 aria-disabled:opacity-50 aria-disabled:cursor-not-allowed ${it.pressed ? 'bg-cyan-500/20 border-cyan-400 text-cyan-200' : `border-white/10 text-gray-400 ${disabled ? '' : 'hover:text-gray-200'}`}`}>
            {it.pressed && <span aria-hidden="true">✓</span>}
            <span>{it.label}</span>
            <span className="text-gray-400" aria-hidden="true">{it.count}</span>
          </button>
        ))}
      </div>
      <p className="text-[10px] text-gray-500 mt-1">Counts are calls in this window</p>
      {announce && <div className="sr-only" role="status" aria-live="polite">{disabled ? '' : live.current.text}</div>}
      {capMsg && <p className="text-[11px] text-amber-400 mt-1" role="status">{capMsg}</p>}
      {note && <p className="text-[11px] text-amber-400 mt-1" data-testid="client-filter-note">{note}</p>}
    </div>
  )
}
