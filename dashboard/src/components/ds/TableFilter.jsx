import React, { useMemo, useState } from 'react'
import { filterRows, countNote, FILTER_MIN, nextFilterQuery } from '../../ds/rowFilter'

/* The shared filter box for a table or list drawn by a page itself.

   const f = useTableFilter(rows, ['name', 'owner', r => r.tags], { noun: 'rule' })
   ... {f.bar}  ... f.shown.map(...)           // f.shown = the rows to draw

   The box appears only when the list has at least `min` rows (default 10); shorter lists draw unchanged. It filters the
   rows already loaded (every word must match, any field), shows "Showing 3 of 40", has a clear button, and says plainly
   when nothing matches. `initial` prefills the query (a link's filter). `f.empty` is true when a non-empty list was filtered down to nothing. */
export function useTableFilter(rows, fields, { min = FILTER_MIN, noun = 'row', label, initial = '' } = {}) {
  // initial: a filter the page was opened with (e.g. /guard/tools?tool=Read); the box then shows even on a short list
  const [query, setQuery] = useState(() => String(initial || ''))
  // the same page opened with another link filter: follow it (adjusting state during render, React's documented pattern)
  const [prevInitial, setPrevInitial] = useState(String(initial || ''))
  if (prevInitial !== String(initial || '')) {
    setPrevInitial(String(initial || ''))
    setQuery(nextFilterQuery({ prevInitial, initial, query }))
  }
  const list = Array.isArray(rows) ? rows : []
  const shown = useMemo(() => filterRows(list, query, fields), [list, query]) // eslint-disable-line react-hooks/exhaustive-deps
  const visible = list.length >= min || !!query
  const name = label || `Filter ${noun}s`
  const bar = visible ? (
    <div className="flex flex-wrap items-center gap-2" data-testid="table-filter">
      <label className="flex items-center gap-2 px-3 py-1 rounded-full bg-black/40 border border-white/10 focus-within:border-cyan-400/60 transition-colors min-w-[14rem]">
        <svg aria-hidden="true" viewBox="0 0 20 20" width="12" height="12" className="text-gray-500" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round"><circle cx="8.5" cy="8.5" r="5.5" /><path d="M13 13l4 4" /></svg>
        <input type="search" value={query} onChange={e => setQuery(e.target.value)} aria-label={name} placeholder={name}
          className="flex-1 bg-transparent outline-none text-[11px] font-mono text-gray-200 placeholder:text-gray-600" data-testid="table-filter-input" />
        {query ? <button type="button" aria-label="Clear the filter" onClick={() => setQuery('')} className="text-gray-500 hover:text-white text-xs leading-none">×</button> : null}
      </label>
      <span className="text-[11px] font-mono text-gray-500" role="status" data-testid="table-filter-count">{countNote(shown.length, list.length, noun)}</span>
      {query && !shown.length ? <span className="text-[11px] font-mono text-gray-400" data-testid="table-filter-none">No {noun} matches "{query}".</span> : null}
    </div>
  ) : null
  return { shown: visible ? shown : list, bar, query, empty: visible && !!query && !shown.length, visible }
}

export default useTableFilter
