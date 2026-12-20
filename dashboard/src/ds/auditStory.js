// Settings > Audit tabs (plan 2026-11-08-every-page-tells-a-story, slice S9): the next step after each tab (Appendix A;
// the export and verify controls stay on their tab). Pure.
const admin = (role) => role == null || role === 'admin'

/** {action, allowed, perm} for an Audit tab; null for an unknown tab. */
export function auditTabAction(tab, { role } = {}) {
  // GET /api/audit needs the audit permission (admin), as do the other two tabs
  if (tab === 'changes') return { action: { label: 'Check the compliance evidence', to: '/settings/audit/compliance' }, allowed: admin(role), perm: 'admin' }
  if (tab === 'compliance') return { action: { label: 'Open the admin audit', to: '/settings/audit/admin' }, allowed: admin(role), perm: 'admin' }
  if (tab === 'admin') return { action: { label: 'Open the setting changes', to: '/settings/audit/changes' }, allowed: admin(role), perm: 'admin' }
  return null
}
