import React, { useState } from 'react'

/* A list that shows its first `limit` items and a button for the rest, so a long run of bullets or sequential lines
   stays tidy. Props: items, render(item, index) -> node (the list item), limit (5), noun ('item'), className, testid.
   Every item is still reachable: 'Show N more' opens all of them, 'Show fewer' folds them again. */
export default function ShowMore({ items = [], render, limit = 5, noun = 'item', className = '', testid, as: Tag = 'ul' }) {
  const [all, setAll] = useState(false)
  const list = Array.isArray(items) ? items : []
  const shown = all ? list : list.slice(0, limit)
  const rest = list.length - shown.length
  return (
    <div data-testid={testid}>
      <Tag className={className}>{shown.map((it, i) => render(it, i))}</Tag>
      {list.length > limit ? (
        <button type="button" aria-expanded={all} onClick={() => setAll(v => !v)} className="mt-1 text-[11px] font-mono text-cyan-300 hover:underline">
          {all ? 'Show fewer' : `Show ${rest} more ${noun}${rest === 1 ? '' : 's'}`}
        </button>
      ) : null}
    </div>
  )
}
