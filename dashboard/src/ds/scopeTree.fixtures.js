// A sample organization in the shape of GET /api/account/org-tree nodes, for the scope tree tests.
const node = (id, kind, name, parent, badges = {}, extra = {}) => ({
  id, kind, name, parent_id: parent, selectable: true, has_children: kind !== 'workspace', badges,
  links: { view: kind === 'org' ? { level: 'org', department: '', workspace: '' } : kind === 'department' ? { level: 'department', department: id, workspace: '' } : { level: 'workspace', department: parent && parent !== 'org' ? parent : '', workspace: id } },
  ...extra,
})
export const sampleNodes = () => [
  node('org', 'org', 'Acme Corp', null, { workspaces: 5, spend_usd: 18.4, issues: 1 }),
  node('eng', 'department', 'Engineering', 'org', { workspaces: 2, spend_usd: 9.2, issues: 1 }),
  node('sup', 'department', 'Customer Support', 'org', { workspaces: 1, spend_usd: 4.1 }),
  node('fin', 'department', 'Finance', 'org', { workspaces: 2, spend_usd: 5.1 }),
  node('eng-prod', 'workspace', 'eng-prod', 'eng', { spend_usd: 5.8, issues: 1 }),
  node('eng-dev', 'workspace', 'eng-dev', 'eng', { spend_usd: 3.4 }),
  node('support-bot', 'workspace', 'support-bot', 'sup', { spend_usd: 4.1 }),
  node('finance-reports', 'workspace', 'finance-reports', 'fin', { spend_usd: 3.0 }),
  node('finance-forecast', 'workspace', 'finance-forecast', 'fin', { spend_usd: 2.1 }),
  node('default', 'workspace', 'default', 'org', { spend_usd: 0 }),
]
// 8 departments of 12 workspaces: the "100 workspaces" case.
export const bigNodes = () => {
  const out = [node('org', 'org', 'Acme Corp', null, { workspaces: 96, spend_usd: 300, issues: 2 })]
  for (let d = 0; d < 8; d++) {
    out.push(node(`d${d}`, 'department', `Dept ${d}`, 'org', { workspaces: 12, spend_usd: 10 }))
    for (let w = 0; w < 12; w++) out.push(node(`w${d}-${String(w).padStart(2, '0')}`, 'workspace', `d${d}-ws-${String(w).padStart(2, '0')}`, `d${d}`, { spend_usd: w, issues: d === 3 && w === 5 ? 1 : 0 }))
  }
  return out
}
// The nav groups of the modern shell (modernNav.js shape), small.
const it = (key, label, to, extra = {}) => ({ key, label, to, icon: 'dot', kids: [], tabs: [], ...extra })
export const sampleGroups = (ws = 'eng-prod') => [
  { id: 'observe', label: 'Observe', items: [it('overview', 'Overview', `/w/${ws}`), it('runs', 'Runs', `/w/${ws}/runs`), it('incidents', 'Incidents', `/w/${ws}/incidents`), it('control-tower', 'Actions', `/w/${ws}/monitor`), it('debug', 'Debug', `/w/${ws}/debug`)] },
  { id: 'evaluate', label: 'Evaluate', items: [it('quality', 'Quality', `/w/${ws}/quality`), it('offline-eval', 'Offline evaluation', `/w/${ws}/offline-eval`)] },
  { id: 'govern', label: 'Govern', items: [it('guard', 'Safety', `/w/${ws}/guard`), it('cost', 'Cost and savings', `/w/${ws}/cost`), it('audit', 'Audit', `/w/${ws}/settings/audit`)] },
  { id: 'context-catalog', label: 'Context catalog', items: [it('explore', 'Browse', `/w/${ws}/context-catalog`)] },
  { id: 'admin', label: 'Admin', items: [
    it('settings', 'Workspace settings', `/w/${ws}/settings`),
    it('account', 'Admin console', '/account', { kids: [
      { label: 'Tree', to: '/account/organization', group: 'Organization' }, { label: 'Departments', to: '/account/departments', group: 'Organization' }, { label: 'Settings', to: '/account/settings', group: 'Organization' },
      { label: 'Users', to: '/account/users', group: 'People and access' }, { label: 'Features', to: '/account/features', group: 'Platform settings' },
    ] }),
  ] },
]
