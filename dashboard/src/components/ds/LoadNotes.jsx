import { useCallback, useState } from 'react'
import { readFailures, withNote } from '../../ds/loadNotes'

/* The note for reads that failed but left the page in place. `loads`: [[label, useLoad state]]; `notes`: from
   useFailNotes. Renders nothing when every read worked. */
export default function LoadNotes({ loads = [], notes = [] }) {
  const failures = readFailures(loads, notes)
  if (!failures.length) return null
  const diagnostic = error => {
    const text = String(error || '')
    const status = text.match(/HTTP\s+([45]\d{2})/i)
    if (status) return `Service returned HTTP ${status[1]}`
    if (/JSON|Unexpected token|DOCTYPE/i.test(text)) return 'Service returned an unexpected response format'
    return 'The service did not return a usable response'
  }
  return <div role="status" data-testid="load-notes" className="rounded-lg border border-amber-400/30 p-3 cc-text-body text-amber-200 space-y-2">
    <p>Could not check: {failures.map(f => f.label).join(', ')}. Other available results remain visible; missing data is not an all-clear.</p>
    <button type="button" className="text-cyan-300 underline" onClick={() => window.location.reload()}>Retry page reads</button>
    <details className="cc-text-meta text-gray-300"><summary>View diagnostics</summary>
      <ul>{failures.map(f => <li key={f.label}>{f.label}: {diagnostic(f.error)}</li>)}</ul>
    </details>
  </div>
}

/* For hand-rolled fetches: `const [notes, fail] = useFailNotes()`, then `.catch(fail('moderation'))`. */
export function useFailNotes() {
  const [notes, setNotes] = useState([])
  const fail = useCallback(label => e => setNotes(cur => withNote(cur, label, e)), [])
  return [notes, fail]
}
