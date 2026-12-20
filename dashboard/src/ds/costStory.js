// Cost pages (plan 2026-11-08-every-page-tells-a-story, slice S4): the query parameters the entity links open them with
// (?model= on By model, ?agent= on By agent) and the one primary action of each Cost tab (Appendix A). Pure.
const MODEL = /^[A-Za-z0-9._:@/-]{1,128}$/
const AGENT = /^[A-Za-z0-9._:@-]{1,128}$/
const get = (p, k) => {
  const q = p && typeof p.get === 'function' ? p : new URLSearchParams(String(p || '').replace(/^\?/, ''))
  return q.get(k) || ''
}
/** The model id of ?model= ('' when absent or not a model id). */
export const paramModel = (params) => { const v = get(params, 'model'); return MODEL.test(v) ? v : '' }
/** The agent id of ?agent= ('' when absent or not an agent id). */
export const paramAgent = (params) => { const v = get(params, 'agent'); return AGENT.test(v) ? v : '' }

// a missing user is the local single-user dashboard (loopback, no login): allowed; the server checks the permission anyway
const isAdmin = (role) => role == null || role === 'admin'

/** {action, allowed, perm, entity?} for a Cost tab; null for an unknown tab. */
export function costTabAction(tab, { role, agent = '' } = {}) {
  if (tab === 'savings') return { action: { label: 'Turn on a strategy', to: '/settings/configuration' }, allowed: isAdmin(role), perm: 'config write' }
  if (tab === 'limits') return { action: { label: 'Set a limit', to: '/admin/budgets' }, allowed: isAdmin(role), perm: 'budget write' }
  if (tab === 'agents') {
    return agent ? { action: { label: `Open ${agent}'s figures`, to: '' }, allowed: true, perm: '', entity: { kind: 'agent', id: agent } }
      : { action: { label: "Open an agent's runs", to: '/runs' }, allowed: true, perm: '' }
  }
  if (tab === 'models') return { action: { label: 'Compare two models', to: '/cost/models' }, allowed: true, perm: '' }
  if (tab === 'combined') return { action: { label: 'Open what guard stopped', to: '/guard' }, allowed: true, perm: '' }
  return null
}
