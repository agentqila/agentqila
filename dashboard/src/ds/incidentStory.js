// Incidents pages (plan 2026-11-08-every-page-tells-a-story, slice S7): the detail's story and the one primary action of
// each Incidents tab (Appendix A). Pure. The plan's "{measure} vs {baseline}" needs an incident record the detail page does
// not read (no incident API on it yet), so the story is the flagged run's own headline, said as such.
import { runStory } from './runStory.js'

/** {text, tone, basis} for the incident detail from the flagged run's GET /api/runs/{id}; null when nothing is recorded. */
export function incidentStory(detail, ctx = {}) {
  const s = runStory('overview', detail, ctx)
  if (!s) return null
  return { ...s, text: `Flagged run: ${s.text.charAt(0).toLowerCase()}${s.text.slice(1)}` }
}

/** {action, allowed, perm, entity?} for an Incidents tab or the detail ('detail'); null for an unknown tab. */
export function incidentTabAction(tab, { run = '' } = {}) {
  const open = (label, to) => ({ action: { label, to }, allowed: true, perm: '' })
  if (tab === 'detail') return run ? { action: { label: 'Open the flagged run', to: '' }, allowed: true, perm: '', entity: { kind: 'run', id: run, tab: 'warnings' } } : open('Pick a run to review', '/runs')
  if (tab === 'open') return open('Pick a run to review', '/runs')
  if (tab === 'feed') return open('Review a flagged run as an incident', '/incidents')
  if (tab === 'agent') return open("Open the agent's runs", '/runs')
  return null
}
