// Quality pages (plan 2026-11-08-every-page-tells-a-story, slice S6): the one primary action of each Quality tab
// (Appendix A). Pure. No figure is claimed: where the plan's action needs data the hub does not read (the failing check,
// the worst provider, the diff step), the action opens the page that holds it.
const admin = (role) => role == null || role === 'admin'   // no user: the local single-user dashboard; the server checks
const write = (role) => role !== 'viewer'

/** {action, allowed, perm} for a Quality tab; null for an unknown tab. */
export function qualityTabAction(tab, { role } = {}) {
  const open = (label, to) => ({ action: { label, to }, allowed: true, perm: '' })
  if (tab === 'dashboard' || tab === 'overview') return open('Compare two setups', '/offline-eval/setups')
  if (tab === 'checks') return open('Compare a good run with a failing one', '/offline-eval/runs')
  if (tab === 'reliability') return open('Open the runs behind the errors', '/runs')
  if (tab === 'setups') return { action: { label: 'Promote the winning setup', to: '/settings/configuration' }, allowed: admin(role), perm: 'config (admin)' }
  if (tab === 'runs') return open('Pick two runs from the list', '/runs')
  if (tab === 'datasets') return { action: { label: 'Run a dataset', to: '/offline-eval/datasets' }, allowed: write(role), perm: 'write' }
  return null
}
