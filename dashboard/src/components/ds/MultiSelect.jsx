import { useEffect, useId, useRef, useState } from 'react'

const INPUT = 'bg-white/5 border border-white/30 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/40'

/** A multi-select dropdown: a button that says what is chosen, and a panel of checkboxes. Keyboard: Enter or Space opens,
 *  Tab moves through the boxes, Escape closes and returns to the button. `options`: [{value, label}]; `selected`: values;
 *  `onChange(next)`. `loading` and `error` are stated in the panel; no options is an empty state, never a blank box. */
export default function MultiSelect({ label, options, selected, onChange, testid, loading = false, error = '', emptyText = 'Nothing to choose from' }) {
  const [open, setOpen] = useState(false)
  const root = useRef(null)
  const button = useRef(null)
  const id = useId()
  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (root.current && !root.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', away)
    return () => document.removeEventListener('mousedown', away)
  }, [open])
  const chosen = new Set(selected)
  const names = options.filter(o => chosen.has(o.value)).map(o => o.label)
  const summary = !selected.length ? 'All' : names.length <= 1 ? (names[0] || `${selected.length} selected`) : `${names.length} selected`
  const toggle = v => onChange(chosen.has(v) ? selected.filter(x => x !== v) : [...selected, v])
  return (
    <div className="relative" ref={root} data-testid={testid}
      onKeyDown={e => { if (e.key === 'Escape' && open) { e.stopPropagation(); setOpen(false); button.current?.focus() } }}>
      <button type="button" ref={button} className={`${INPUT} flex items-center gap-1`} aria-haspopup="true" aria-expanded={open}
        aria-controls={`${id}-panel`} onClick={() => setOpen(v => !v)} data-testid={testid ? `${testid}-button` : undefined}>
        <span className="text-gray-400 font-mono">{label}:</span>
        <span title={names.join(', ') || undefined}>{summary}</span>
        <span aria-hidden="true" className="text-gray-500">&#9662;</span>
      </button>
      {open ? (
        <div id={`${id}-panel`} role="group" aria-label={label} data-testid={testid ? `${testid}-panel` : undefined}
          className="absolute z-30 mt-1 min-w-[14rem] max-w-[22rem] max-h-64 overflow-y-auto rounded-lg border border-white/20 bg-[#0d1117] shadow-2xl p-1.5 text-xs">
          {loading ? <p className="px-2 py-1 text-gray-400" role="status">Loading…</p> : null}
          {error ? <p className="px-2 py-1 text-amber-300" role="alert">{error}</p> : null}
          {!loading && !error && options.length === 0 ? <p className="px-2 py-1 text-gray-400">{emptyText}</p> : null}
          {options.map(o => (
            <label key={o.value} className="flex items-center gap-2 px-2 py-1 rounded cursor-pointer hover:bg-white/5">
              <input type="checkbox" checked={chosen.has(o.value)} onChange={() => toggle(o.value)} data-testid={testid ? `${testid}-option-${o.value}` : undefined} />
              <span className="text-gray-200 break-words min-w-0">{o.label}</span>
            </label>
          ))}
          {selected.length ? (
            <button type="button" className="mt-1 w-full text-left px-2 py-1 text-cyan-300 font-mono hover:underline" onClick={() => onChange([])}>Clear {label.toLowerCase()} filter</button>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}
