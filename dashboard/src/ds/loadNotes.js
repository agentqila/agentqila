// Reads whose failure must not blank the page layout: they keep an empty value (null, []), but the failure is carried
// and shown, never presented as "No data". One shared helper for every such read (useLoad's `soft` option,
// useFailNotes for hand-rolled fetches, <LoadNotes/> for the note).
import { isScopeChange } from '../scopeState.js'
import { errorWords } from './errorWords.js'

/** What a failed read says: a sentence of what happened and what to do (ds/errorWords.js), never raw JavaScript text. */
export function failureText(e) {
  return e ? errorWords(e).slice(0, 240) : 'The server did not answer. Try again; if it keeps happening run "aq doctor".'
}

/** useLoad state after a soft read failed: the empty value stays in `data`, the error is kept. null for a scope change
 *  (that read was cancelled on purpose, it shows nothing). */
export function softFailure(e, soft) {
  if (isScopeChange(e)) return null
  return { loading: false, data: soft, error: failureText(e) }
}

/** The failures to show: loads = [[label, useLoad state]], notes = [{label, error}]. */
export function readFailures(loads = [], notes = []) {
  const out = []
  for (const l of loads) {
    if (Array.isArray(l) && l[1] && l[1].error) out.push({ label: l[0], error: l[1].error })
  }
  for (const n of notes || []) if (n && n.error) out.push({ label: n.label, error: n.error })
  const seen = new Set()
  return out.filter(f => !seen.has(f.label) && seen.add(f.label))  // one line per read, not per attempt
}

/** One sentence for a list of failures; '' when there are none. */
export function describeFailures(list) {
  if (!list || !list.length) return ''
  const what = list.map(f => `${f.label} (${f.error})`).join('; ')
  return `Not loaded, so shown empty: ${what}. This is a failed read, not an absence of data.`
}

/** Add (or replace) a note for `label`; returns a new list. */
export function withNote(notes, label, e) {
  if (isScopeChange(e)) return notes
  return [...notes.filter(n => n.label !== label), { label, error: failureText(e) }]
}

/** A catch handler for one read inside a multi-read loader: records the failure in `failed` ([{label, error}], returned
 *  by the loader and shown by <LoadNotes notes=…/>) and resolves to `soft`, so the loader's other reads still count. */
export function trapRead(failed, label, soft = null) {
  return e => {
    if (!isScopeChange(e)) failed.push({ label, error: failureText(e) })
    return soft
  }
}

/** Read a JSON answer; an HTTP error status throws (so a failed read is told apart from an empty one). */
export async function readOk(fetcher, path) {
  const r = await fetcher(path)
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  return r.json()
}
