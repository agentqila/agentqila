// The "Get started" checklist, drawn from GET /api/onboarding (Rust: cc-policy::onboarding). Pure (node --test): this file decides nothing about
// what is done; it only turns the server's answer into links, a ring and the words the buttons need.
import { ADMIN_PAGES } from './adminLayout.js'

export const GET_STARTED_PATH = '/account/get-started'
const arr = (x) => (Array.isArray(x) ? x : [])

/** Where a step's button goes: an Admin page of the viewer's own nav (so never a page the sidebar hides), else the path; null when neither. */
export function stepTo(step, rows = null, ctx = null) {
  if (step.path) return step.path
  if (!step.page) return null
  if (rows) { const r = rows.get ? rows.get(step.page) : null; return r && !r.hidden ? r.to : null }
  const p = ADMIN_PAGES[step.page]
  if (!p) return null
  return (ctx && ctx.mode === 'shared' ? p.shared : (p.local || p.plain)) || null
}

/** The progress ring: circumference 100 so the dash length is the percent. */
export function ringDash(percent) {
  const p = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)))
  return { dash: `${p} ${100 - p}`, label: `${p} percent done` }
}

/** One sentence of progress: "2 of 6 done" (skipped steps counted apart so a skip never reads as done). */
export function progressLine(d) {
  if (!d || d.ok === false) return ''
  const sk = d.skipped ? `, ${d.skipped} skipped` : ''
  return `${d.done} of ${d.total} done${sk}`
}

/** The words of a step's state chip. An unchecked step is one the install could not tell about, so only the person can say it is done. */
export function stateWord(step) {
  if (step.state === 'done') return step.source === 'detected' ? 'Done (detected)' : 'Done (marked)'
  if (step.state === 'skipped') return 'Skipped'
  return step.checked ? 'To do' : 'To do (could not be checked)'
}

/** The buttons a step offers: a to-do step can be marked or skipped; a marked or skipped one can be undone; a detected-done step has none. */
export function stepActions(step, canSave) {
  if (!canSave) return []
  if (step.state === 'todo') return [{ action: 'done', label: 'Mark done' }, { action: 'skip', label: 'Skip' }]
  if (step.source === 'marked') return [{ action: 'reset', label: 'Undo' }]
  return []
}

/** The first step still to do, or null. */
export function nextStep(d) {
  return arr(d && d.steps).find(s => s.id === d.next) || null
}

/** Whether the Overview / Admin home banner shows: the server says so, never from a failed read. */
export function showBanner(d) {
  return !!(d && d.ok !== false && d.show_banner)
}
