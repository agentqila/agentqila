// Where the top Admin tab opens: the first Admin page this viewer can open, named directly (no redirect through /account, so no flash of
// another page and no workspace page in between). Pure, node --test.
//
// The console's Organization group carries `to` (its home, the Organization tree); a role view may remove that group, and then the first row of
// the first group left is the landing. The "Get started" row sits above the groups (group id 'start') and is the landing only when nothing else is.
export const ADMIN_FALLBACK = '/account/organization'

/** The landing of the Admin area for the console nav `sections` (accountNavFor(ctx, view)). */
export function adminHomeTo(sections) {
  const list = (sections || []).filter(s => s && ((s.items || []).length > 0 || s.to))
  const real = list.filter(s => s.id !== 'start')
  const home = real.find(s => s.to)
  if (home) return home.to
  const first = real.find(s => (s.items || []).some(i => i.to))
  if (first) return first.items.find(i => i.to).to
  const start = list.find(s => (s.items || []).some(i => i.to))
  return start ? start.items.find(i => i.to).to : ADMIN_FALLBACK
}
