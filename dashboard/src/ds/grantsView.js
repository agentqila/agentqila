// Pure helpers of the Admin Grants screen. They only label what the API returned; every access decision (who can do
// what, the effective privilege, which grant wins) is Rust's and arrives as data.

export const GRANTS_INTRO = 'A grant gives a person or group access to a catalog, a namespace, or one asset: an agent, skill, MCP server, dataset or tool.'
export const GRANTS_RULES = 'An agent can never do more than the person it acts for. A grant on a namespace covers every asset in it. A grant on one asset opens only that asset.'

// The ladder the engine knows today, lowest first. (Other verbs are not part of the engine yet.)
export const PRIVILEGES = ['browse', 'read', 'content', 'manage']

// Verbs the access plan adds (slice A1 of docs/superpowers/plans/2026-10-31-access-control-rbac-acl-abac.md). They are
// listed so the form says what is coming, but they cannot be granted: the engine only knows the four above.
export const PLANNED_VERBS = [
  { id: 'use', label: 'use', reason: 'Planned: slice A1 of the access control plan' },
  { id: 'invoke', label: 'invoke', reason: 'Planned: slice A1 of the access control plan' },
  { id: 'delegate', label: 'delegate', reason: 'Planned: slice A1 of the access control plan' },
]

export const ASSET_KINDS = [['agent', 'Agent'], ['skill', 'Skill'], ['mcp_server', 'MCP server'], ['dataset', 'Dataset'], ['tool', 'Tool']]
const ASSET_KIND_LABEL = Object.fromEntries(ASSET_KINDS)

// Who can be granted today: the write API takes a user or a group. The others are listed so the page says why not.
export const WHO_KINDS = [
  { id: 'user', label: 'Person', enabled: true },
  { id: 'group', label: 'Group', enabled: true },
  { id: 'agent', label: 'Agent', enabled: false, reason: 'Agents inherit the access of the person they act for; they cannot be granted directly yet.' },
  { id: 'service_principal', label: 'Service principal', enabled: false, reason: 'Service principals cannot be granted directly yet.' },
]

const KIND_LABEL = { user: 'Person', group: 'Group', agent: 'Agent', service_principal: 'Service' }

// 'user' | 'group' | 'agent' | 'service_principal': what the server said, else guessed from the id (grp_ is a group).
export function principalKind(principal, serverKind) {
  if (Object.hasOwn(KIND_LABEL, serverKind)) return serverKind
  return /^grp_/.test(String(principal)) ? 'group' : 'user'
}
export const kindLabel = kind => KIND_LABEL[kind] || 'Person'

// What a grant is on: {kind, name, detail}. `node` is the tree node, `asset` the asset the page looked up
// ({kind, name}); either may be missing.
export function onInfo(scope, node, asset) {
  if (/^asset_/.test(String(scope))) {
    const k = asset?.kind
    return { kind: 'Asset', name: asset?.name || scope, detail: ASSET_KIND_LABEL[k] || k || '' }
  }
  const kind = { org: 'Organization', catalog: 'Catalog', namespace: 'Namespace' }[node?.kind]
    || ({ org: 'Organization', cat: 'Catalog', ns: 'Namespace' }[String(scope).split('_')[0]] || 'Node')
  return { kind, name: node?.name || scope, detail: '' }
}

// "2026-10-31" from an ISO time; '' when there is none.
export function grantDate(iso) {
  return typeof iso === 'string' && /^\d{4}-\d{2}-\d{2}/.test(iso) ? iso.slice(0, 10) : ''
}

// One display row. `ctx`: {nodes (id -> tree node), assets (id -> {kind, name}), kinds ("principal|scope" -> principal_kind
// from the per-node grants), mirrors (node id -> mirror fact)}. A grant is locked when a connector wrote it
// (granted_by "connector:<id>") or its node is a connector's mirror: the page cannot revoke it.
export function grantRow(g, ctx = {}) {
  const kind = principalKind(g.principal, g.principal_kind || ctx.kinds?.[`${g.principal}|${g.scope}`])
  const on = onInfo(g.scope, ctx.nodes?.[g.scope], ctx.assets?.[g.scope])
  const locked = /^connector:/.test(String(g.granted_by || '')) || !!ctx.mirrors?.[g.scope]
  return {
    key: `${g.principal}|${g.scope}`, who: g.principal, whoKind: kind, whoLabel: kindLabel(kind),
    onKind: on.kind, onName: on.name, onDetail: on.detail, onId: g.scope,
    can: g.privilege, by: g.granted_by || '', when: grantDate(g.granted_at),
    locked, lockedText: locked ? 'Managed by Databricks' : '',
  }
}

// The scope the add form sends: the picked asset's id, or the picked node.
export function formScope(form) {
  return form.onKind === 'asset' ? form.asset : form.node
}
export function canGrant(form) {
  return !!form.principal && !!formScope(form) && PRIVILEGES.includes(form.privilege)
}
