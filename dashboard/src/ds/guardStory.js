// Safety / Guard pages (plan 2026-11-08-every-page-tells-a-story, slice S5): the query parameters the entity links open
// them with (?rule= on Guard, ?tool= on Tool decisions, ?alert= on Alerts) and the one primary action of each Safety tab
// (Appendix A). Pure. Nothing here invents a figure: a missing top rule means the action opens the rules list.
const RULE = /^[A-Za-z0-9._:@-]{1,128}$/
const TOOL = /^[A-Za-z0-9._:@/-]{1,128}$/
const ALERT = /^[A-Za-z0-9._:@-]{1,128}$/
const get = (p, k) => {
  const q = p && typeof p.get === 'function' ? p : new URLSearchParams(String(p || '').replace(/^\?/, ''))
  return q.get(k) || ''
}
export const paramRule = (p) => { const v = get(p, 'rule'); return RULE.test(v) ? v : '' }
export const paramTool = (p) => { const v = get(p, 'tool'); return TOOL.test(v) ? v : '' }
export const paramAlert = (p) => { const v = get(p, 'alert'); return ALERT.test(v) ? v : '' }

/** {id, name} of the rule that fired most, from GET /api/rules/analytics (top_rules); null when not known. */
export function topRuleOf(d) {
  const t = d && typeof d === 'object' && Array.isArray(d.top_rules) ? d.top_rules[0] : null
  const id = t && (t.rule_id || t.id)
  return id ? { id: String(id), name: String(t.name || id) } : null
}

// a missing user is the local single-user dashboard (loopback, no login); the server checks the permission anyway
const admin = (role) => role == null || role === 'admin'

/** {action, allowed, perm, entity?} for a Safety tab; null for an unknown tab. ctx: role, rule ({id, name}: the linked or
    top rule), tool (the linked tool). */
export function guardTabAction(tab, { role, rule = null, tool = '' } = {}) {
  if (tab === 'guard') {
    return rule ? { action: { label: `Edit rule ${rule.name}`, to: '' }, allowed: admin(role), perm: 'rule write', entity: { kind: 'rule', id: rule.id } }
      : { action: { label: 'Open the rules', to: '/guard?tab=rules' }, allowed: true, perm: '' }
  }
  if (tab === 'security') return { action: { label: 'Review content protection settings', to: '/settings/privacy' }, allowed: admin(role), perm: 'admin' }
  if (tab === 'alerts') return { action: { label: 'Retry failed deliveries', to: '/guard/alerts' }, allowed: admin(role), perm: 'admin' }
  if (tab === 'tools') {
    return tool ? { action: { label: `Show decisions for ${tool}`, to: '' }, allowed: true, perm: '', entity: { kind: 'tool', id: tool } }
      : { action: { label: 'Open the run of a refused call', to: '/runs' }, allowed: true, perm: '' }
  }
  if (tab === 'attachments') return { action: { label: 'Open the attachment rules', to: '/guard?tab=rules' }, allowed: true, perm: '' }
  // the UI knows read vs write only; who may decide which approval is the server's call (namespace grants)
  if (tab === 'approvals') return { action: { label: 'Approve or reject', to: '/guard/approvals' }, allowed: role !== 'viewer', perm: 'write' }
  return null
}
