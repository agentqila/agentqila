// Fixtures for the role-views tests: the shapes GET /api/me/view and GET /api/account/role-schema answer (small, but the
// same fields). Used by tests only.

export const SCHEMA = {
  capabilities: [
    { id: 'overview.view', group: 'observe', summary: 'See the overview', actions: ['read'], surfaces: ['nav:overview'], data_depth: 'totals', min_level: 'agent', needs: [], conflicts: [], tier: 'normal' },
    { id: 'runs.view_rows', group: 'observe', summary: 'Open individual runs', actions: ['read'], surfaces: ['nav:runs'], data_depth: 'runs', min_level: 'workspace', needs: ['overview.view'], conflicts: [], tier: 'sensitive' },
    { id: 'incidents.view', group: 'observe', summary: 'See incidents', actions: ['read'], surfaces: ['nav:incidents'], data_depth: 'totals', min_level: 'workspace', needs: ['overview.view'], conflicts: [], tier: 'normal' },
    { id: 'cost.view_totals', group: 'govern', summary: 'See cost totals', actions: ['read'], surfaces: ['nav:cost'], data_depth: 'totals', min_level: 'workspace', needs: ['overview.view'], conflicts: [], tier: 'normal' },
    { id: 'audit.read', group: 'govern', summary: 'Read the audit trail', actions: ['audit'], surfaces: ['nav:audit'], data_depth: 'totals', min_level: 'org', needs: [], conflicts: ['cost.hidden'], tier: 'sensitive' },
    { id: 'cost.hidden', group: 'govern', summary: 'Hide cost from reports', actions: [], surfaces: [], data_depth: 'totals', min_level: 'workspace', needs: [], conflicts: ['audit.read'], tier: 'normal' },
    { id: 'roles.manage', group: 'admin', summary: 'Manage roles', actions: ['users'], surfaces: ['nav:account'], data_depth: 'totals', min_level: 'org', needs: [], conflicts: [], tier: 'sensitive' },
  ],
  presets: [
    { id: 'admin', name: 'Admin', level: 'org', summary: 'Everything', capabilities: ['overview.view', 'runs.view_rows', 'incidents.view', 'cost.view_totals', 'audit.read', 'roles.manage'], actions: [] },
    { id: 'viewer', name: 'Viewer', level: 'org', summary: 'Read only', capabilities: ['overview.view', 'incidents.view'], actions: [] },
  ],
  levels: ['org', 'department', 'workspace', 'application', 'agent', 'namespace'],
  groups: [{ id: 'observe', label: 'Observe' }, { id: 'evaluate', label: 'Evaluate' }, { id: 'govern', label: 'Govern' }, { id: 'connect', label: 'Connect' }, { id: 'admin', label: 'Admin' }],
  data_depths: ['totals', 'runs'],
  tiers: ['normal', 'sensitive'],
  surfaces: ['nav:overview', 'nav:runs', 'nav:incidents', 'nav:cost', 'nav:audit', 'nav:account', 'nav:settings'],
  metrics: [{ metric: 'cost_total', capability: 'cost.view_totals' }],
  density: ['simple', 'full'],
  profile: { fields: ['landing', 'nav.groups', 'nav.pinned', 'nav.hidden', 'dashboard', 'density'], max_pinned: 6 },
}

/** A restricted view: Finance reviewer (cost + overview + incidents), landing on cost, runs hidden by nothing, control-tower open. */
export const VIEW_FINANCE = {
  ok: true, role_views: true, restricted: true, org_role: 'viewer', roles: [{ id: 'crole_0123456789abcdef', name: 'Finance reviewer', kind: 'custom' }],
  capabilities: ['overview.view', 'cost.view_totals', 'incidents.view'], actions: ['read'], data_depth: 'totals', aggregate_only: true,
  pages: ['overview', 'control-tower', 'incidents', 'cost'],
  profile: { landing: 'cost', density: 'full', dashboard: '', nav: { groups: ['govern', 'observe'], pinned: ['cost'], hidden: ['control-tower'] } },
  nav: { groups: [{ id: 'govern', label: 'Govern', items: [{ key: 'cost' }] }, { id: 'observe', label: 'Observe', items: [{ key: 'overview' }, { key: 'incidents' }] }], pinned: ['cost'], hidden: ['control-tower'] },
  landing: 'cost', preview: null, epoch: 'e1',
}

/** The view of an unrestricted person (flag on): nothing narrows. */
export const VIEW_OPEN = { ...VIEW_FINANCE, restricted: false, org_role: 'admin', pages: ['overview', 'runs', 'cost'], landing: 'overview' }

export const VIEW_FLAG_OFF = { ...VIEW_FINANCE, role_views: false, restricted: false, preview: null }

export const VIEW_PREVIEW = { ...VIEW_FINANCE, preview: { role: 'crole_0123456789abcdef', name: 'Finance reviewer', honoured: true, node: '' } }

export const ROLES = [
  { id: 'crole_0123456789abcdef', name: 'Finance reviewer', description: 'Cost only', level: 'workspace', owner: { kind: 'org', id: 'org_default' }, version: 3, assignments: 2,
    capabilities: ['overview.view', 'cost.view_totals'], legacy_actions: [], profile: { landing: 'cost' }, status: 'active' },
  { id: 'crole_1111111111111111', name: 'Old auditor', description: '', level: 'org', owner: { kind: 'org', id: 'org_default' }, version: 1, assignments: 0,
    capabilities: ['audit.read'], legacy_actions: ['token'], profile: {}, status: 'archived' },
]

export const HISTORY = [
  { version: 3, capabilities: ['overview.view', 'cost.view_totals'], saved_by: 'root', saved_at: '2026-11-20T10:00:00Z', note: '', changes: { capabilities_added: ['cost.view_totals'], capabilities_removed: [], profile_changed: ['landing'] } },
  { version: 2, capabilities: ['overview.view'], saved_by: 'root', saved_at: '2026-11-19T10:00:00Z', note: 'trim', changes: { capabilities_added: [], capabilities_removed: ['incidents.view'], profile_changed: [] } },
]
