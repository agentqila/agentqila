// Every call of the workspace pages and the Account console (spec 7.2), in one place so the shapes are easy to adjust.
// Each function resolves with the response body (lists unwrapped and normalised) or throws an ApiError carrying the
// server's fixed error message. A request ended by a workspace or scope change rejects with that abort, which callers
// swallow (unlessScopeChanged).
import { apiFetch, isScopeChange, scope } from './api'
import { setScopeInfo } from './ds/catalogScope.js'
import { refusalWords, sharedOnlyFrom } from './ds/workspaceMode.js'
import { promptRequest } from './ds/prompts.js'

export class ApiError extends Error {
  constructor(message, status, body) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.body = body && typeof body === 'object' ? body : null  // the refusal's fields (a 409 version_conflict carries the current role)
    // A shared-only refusal (404 with `code` and `reason`, see ds/workspaceMode.sharedOnlyFrom) keeps both for the page.
    const refused = sharedOnlyFrom(status, body)
    this.code = refused ? refused.code : (body && typeof body.code === 'string' ? body.code : undefined)
    this.reason = refused ? refused.reason : (body && typeof body.reason === 'string' ? body.reason : undefined)
  }
}

const enc = encodeURIComponent

async function call(method, path, body) {
  const opts = { method }
  if (body !== undefined) {
    opts.headers = { 'Content-Type': 'application/json' }
    opts.body = JSON.stringify(body)
  }
  const r = await apiFetch(path, opts)
  const d = await r.json().catch(e => { if (isScopeChange(e)) throw e; return {} })
  if (!r.ok) throw new ApiError(refusalWords((d && (d.error || d.detail)) || `HTTP ${r.status}`), r.status, d)
  return d
}

const get = path => call('GET', path)

// A list answer: the array itself or wrapped as {key: [...]}.
function list(d, key) {
  if (Array.isArray(d)) return d
  return d && Array.isArray(d[key]) ? d[key] : []
}

function qs(params) {
  const p = Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null && v !== '')
  return p.length ? `?${p.map(([k, v]) => `${enc(k)}=${enc(v)}`).join('&')}` : ''
}

// ---- normalisers (accept the spec's names and the store's) ----

export function normWorkspace(w) {
  const id = w.id ?? w.workspace_id
  return { ...w, id, name: w.name ?? id, ws_role: w.ws_role ?? w.role ?? null }
}

export function normMember(m) {
  const id = m.principal_id ?? m.principal ?? m.id
  // options / cap / capped / effective_role / locked / org_role are the server's (Rust) view of the row (phase B).
  return { ...m, principal_id: id, kind: m.kind || 'user', display_name: m.display_name ?? m.name ?? id,
    ws_role: m.ws_role, via: m.via ?? null }
}

export function normToken(t) {
  return { ...t, principal_id: t.principal_id ?? t.principal ?? null, workspace_id: t.workspace_id ?? t.workspace ?? null }
}

export function normPrincipal(p) {
  const id = p.principal_id ?? p.id
  return { ...p, id, display_name: p.display_name ?? p.name ?? id, kind: p.kind || 'user' }
}

// ---- workspace (member) routes ----

export const wsApi = {
  myWorkspaces: () => get('/api/workspaces').then(d => list(d, 'workspaces').map(normWorkspace)),
  summary: ws => get(`/api/w/${enc(ws)}/summary`),
  members: ws => get(`/api/w/${enc(ws)}/members`).then(d => list(d, 'members').map(normMember)),
  setMember: (ws, principalId, wsRole) => call('PUT', `/api/w/${enc(ws)}/members/${enc(principalId)}`, { ws_role: wsRole }),
  removeMember: (ws, principalId) => call('DELETE', `/api/w/${enc(ws)}/members/${enc(principalId)}`),
  myTokens: ws => get(`/api/w/${enc(ws)}/tokens`).then(d => list(d, 'tokens').map(normToken)),
  allTokens: ws => get(`/api/w/${enc(ws)}/tokens/all`).then(d => list(d, 'tokens').map(normToken)),
  // -> {token, token_id, prefix, expires_at}: the only time the token is shown.
  attribution: ws => get(`/api/w/${enc(ws)}/attribution`),
  mapProfile: (ws, client) => call('PUT', `/api/w/${enc(ws)}/attribution/profiles/${enc(client)}`, {}),
  unmapProfile: (ws, client) => call('DELETE', `/api/w/${enc(ws)}/attribution/profiles/${enc(client)}`),
  createToken: (ws, { name, expires_days }) => call('POST', `/api/w/${enc(ws)}/tokens`, { name, expires_days }),
  // -> {ok, replicas: {acked, pending}}
  revokeToken: (ws, tokenId) => call('DELETE', `/api/w/${enc(ws)}/tokens/${enc(tokenId)}`),
  // Slice 2 spec 7.1. -> {tools: [{asset_id, kind, name, catalog_*, namespace_*, verdict, chain_failed}], policy:
  // {unregistered_tools}, policy_version} (ds/toolAccess accessRows reads it).
  tools: ws => get(`/api/w/${enc(ws)}/tools`),
  // -> {counts: [{tool, outcome, count, last_seen}], rows: [decision rows, newest first], rows_scope: all | own}
  toolAccess: (ws, days = 7) => get(`/api/w/${enc(ws)}/tool-access${qs({ days })}`),
  // C3 R3. -> {servers: [{server_id, asset_id, name, status, url: "/mcp/<ws>/<name>", tools_allowed}]}
  mcpServers: ws => get(`/api/w/${enc(ws)}/mcp-servers`),
  // Application use list. -> {used_by: {asset_id: applications with an explicit use grant}}
  resourceUse: ws => get(`/api/w/${enc(ws)}/resource-use`),
  // C3 R4 A2A gateway. -> {agents: [{agent_id, asset_id, name, status, url: "/a2a/<ws>/<name>", card_path:
  // "/a2a/<ws>/<name>/.well-known/agent-card.json", may_call, reason}]} (never the upstream or a reference)
  agents: ws => get(`/api/w/${enc(ws)}/agents`),
  agentStatus: ws => get(`/api/w/${enc(ws)}/agent-status`),
  // Capability coverage matrix. params: {days, application, mode, department}. -> see ds/capabilityCoverageView.js
  capabilityCoverage: (ws, params = {}) => get(`/api/w/${enc(ws)}/governance/capability-coverage${qs(params)}`),
  // Autowire enrolment: agent IDs a process reported that no application lists yet. -> {proposals: [{agent, application_id, application_name,
  // framework, sdk_version, state, seen_count, first_seen, last_seen}]}; approve adds the ID to the application, dismiss hides it.
  agentProposals: ws => get(`/api/w/${enc(ws)}/agent-proposals`),
  approveAgentProposal: (ws, applicationId, agent) => call('POST', `/api/w/${enc(ws)}/agent-proposals/${enc(applicationId)}/${enc(agent)}/approve`, {}),
  dismissAgentProposal: (ws, applicationId, agent) => call('POST', `/api/w/${enc(ws)}/agent-proposals/${enc(applicationId)}/${enc(agent)}/dismiss`, {}),
  setAgentAutoRegister: (ws, autoRegister) => call('PUT', `/api/w/${enc(ws)}/agent-proposals/settings`, { auto_register: !!autoRegister }),
  // Slice 4 spec 7.1. -> {workspace_id, name, period, spend_usd, spend_micros, requests, cache_savings_usd,
  // compression_savings_usd, spent_micros, limit_micros, pct, forecast_micros, resets_at_s, enforce, warn_pct,
  // limit_usd, status: budget.rs status}; limit_* / pct / enforce null without a budget.
  budget: ws => get(`/api/w/${enc(ws)}/budget`),
  // C3 R3 CT25 (shared mode only). -> {budgets: {tool?: {name: n|null}, code?, document?, table?}, updated_at, updated_by,
  // limits: {min, max, tool_name_max, defaults}}; budgets {} = every default. PUT (workspace admins) takes the same
  // `budgets` object whole and answers {ok, changed, budgets, ...}.
  contextBudgets: ws => get(`/api/w/${enc(ws)}/context-budgets`),
  putContextBudgets: (ws, budgets) => call('PUT', `/api/w/${enc(ws)}/context-budgets`, budgets),
  // C3 R4 RA12 / RA15 (shared mode only). -> {policy: {server_history: allow|refuse, store: allow|no_store}, updated_at,
  // updated_by, choices}. PUT (workspace admins) takes the same `policy` object whole and answers {ok, changed, policy, ...}.
  // Projects (shared mode). -> {projects: [{id, name, kind, workspace}]}; project -> {id, name, kind, owner, members, catalogs,
  // runs}; createProject -> {id}. Writes need a workspace admin; the server's fixed codes are the error messages.
  projects: ws => get(`/api/w/${enc(ws)}/projects`),
  project: (ws, id) => get(`/api/w/${enc(ws)}/projects/${enc(id)}`),
  createProject: (ws, body) => call('POST', `/api/w/${enc(ws)}/projects`, body),
  setProjectMember: (ws, id, principalId) => call('PUT', `/api/w/${enc(ws)}/projects/${enc(id)}/members/${enc(principalId)}`, {}),
  removeProjectMember: (ws, id, principalId) => call('DELETE', `/api/w/${enc(ws)}/projects/${enc(id)}/members/${enc(principalId)}`),
  bindProjectCatalog: (ws, id, catalogId) => call('PUT', `/api/w/${enc(ws)}/projects/${enc(id)}/catalogs/${enc(catalogId)}`, {}),
  unbindProjectCatalog: (ws, id, catalogId) => call('DELETE', `/api/w/${enc(ws)}/projects/${enc(id)}/catalogs/${enc(catalogId)}`),
  responsesPolicy: ws => get(`/api/w/${enc(ws)}/responses-policy`),
  putResponsesPolicy: (ws, policy) => call('PUT', `/api/w/${enc(ws)}/responses-policy`, policy),
}

// ---- Account console (org admins) ----

// The organization tree (server: Rust cc-policy org_tree). One read endpoint; the tabs' writes are the existing endpoints.
export const orgTreeApi = {
  // rename the organization (org admins; the server validates and audits) -> {ok, name}
  rename: name => call('PUT', '/api/account/org-name', { name }),
  read: (params = {}) => {
    const q = new URLSearchParams()
    for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== '') q.set(k, String(v))
    const s = q.toString()
    return get(`/api/account/org-tree${s ? `?${s}` : ''}`)
  },
}

// The admin feature switches the Organization page's Features tab uses (plan first, then the confirmed switch). A blocked plan is a
// 409 whose body carries the plan with the Rust reasons.
export const featuresApi = {
  plan: body => call('POST', '/api/features/plan', body),
  switch: body => call('POST', '/api/features/switch', { ...body, confirm: true }),
}

export const accountApi = {
  departments: () => get('/api/account/departments').then(d => list(d, 'departments')),
  departmentPolicy: id => get(`/api/account/departments/${enc(id)}/policy`),
  saveDepartmentPolicy: (id, body) => call('PUT', `/api/account/departments/${enc(id)}/policy`, body),
  previewDepartment: (ws, id) => get(`/api/account/workspaces/${enc(ws)}/department-preview/${enc(id)}`),
  createDepartment: body => call('POST', '/api/account/departments', body),
  sampleOrg: () => get('/api/account/sample-org'),
  loadSampleOrg: force => call('POST', '/api/account/sample-org', force ? { force: true } : {}),
  removeSampleOrg: () => call('DELETE', '/api/account/sample-org'),
  splitPlan: (source = 'ws_default', moveHistory = true) => get(`/api/account/split-by-client?source=${enc(source)}${moveHistory ? '' : '&move_history=false'}`),
  splitApply: (source = 'ws_default', moveHistory = true) => call('POST', '/api/account/split-by-client', moveHistory ? { source } : { source, move_history: false }),
  splitUndo: manifest => call('POST', '/api/account/split-by-client/undo', { manifest }),
  updateDepartment: (id, body) => call('PATCH', `/api/account/departments/${enc(id)}`, body),
  assignDepartment: (ws, body) => call('PUT', `/api/account/workspaces/${enc(ws)}/department`, body),
  setupWorkspace: body => call('POST', '/api/account/onboarding/workspace', body),
  workspaces: () => get('/api/account/workspaces').then(d => list(d, 'workspaces').map(normWorkspace)),
  workspace: id => get(`/api/account/workspaces/${enc(id)}`).then(d => normWorkspace(d.workspace || d)),
  // body: {name, description, bindings: [{catalog, access}], runs_schema_id, members, admins, grant_runs_read}
  createWorkspace: body => call('POST', '/api/account/workspaces', body),
  updateWorkspace: (id, patch) => call('PATCH', `/api/account/workspaces/${enc(id)}`, patch),
  // Phase B. Transfer: {ok, workspace_id, owner: {principal, ws_role}, demoted: {principal, ws_role} | null, replicas}.
  // Delete (archived only, org admins): body {confirm: <the workspace name>} -> {ok, workspace_id, erased_rows, removed, replicas}.
  // Refusals carry {error, reason}: 422 above_org_role | same_principal | confirm_mismatch; 409 last_workspace_admin |
  // not_archived | has_applications | has_delegations; 403 default_workspace.
  transferOwnership: (id, toPrincipal) => call('POST', `/api/account/workspaces/${enc(id)}/transfer-ownership`, { to_principal: toPrincipal }),
  deleteWorkspace: (id, confirm) => call('DELETE', `/api/account/workspaces/${enc(id)}`, { confirm }),
  bind: (id, catalogId, access) => call('PUT', `/api/account/workspaces/${enc(id)}/bindings/${enc(catalogId)}`, { access }),
  unbind: (id, catalogId) => call('DELETE', `/api/account/workspaces/${enc(id)}/bindings/${enc(catalogId)}`),
  // C3 R3 SO9 (shared mode only) -> {rpm, streams, updated_at, updated_by}; null = no quota.
  quotas: id => get(`/api/account/workspaces/${enc(id)}/quotas`),
  putQuotas: (id, body) => call('PUT', `/api/account/workspaces/${enc(id)}/quotas`, body),
  // Embedded SDK (shared mode). runtime -> {workspace_id, placement, bundle_ttl_s, max_lease_micros, updated_at, updated_by,
  // limits}; setRuntime(id, subset) -> {ok, changed, runtime}; runtimeHosts -> [{host_id, principal_id, sdk_language,
  // sdk_version, core_build, bundle_version, first_seen, last_seen, records_accepted, records_refused, records_dropped,
  // lease_grants}]
  runtime: id => get(`/api/account/workspaces/${enc(id)}/runtime`),
  setRuntime: (id, patch) => call('PUT', `/api/account/workspaces/${enc(id)}/runtime`, patch),
  runtimeHosts: id => get(`/api/account/workspaces/${enc(id)}/runtime/hosts`).then(d => list(d, 'hosts')),
  principals: ({ kind, q } = {}) => get(`/api/account/principals${qs({ kind, q })}`).then(d => list(d, 'principals').map(normPrincipal)),
  // Not in the 7.2 table: a group's members. Answers null when the server has no such read.
  group: id => get(`/api/account/groups/${enc(id)}`).then(d => {
    const g = d.group || d
    return { ...normPrincipal(g), members: Array.isArray(g.members) ? g.members.map(normPrincipal) : null }
  }),
  createGroup: name => call('POST', '/api/account/groups', { name }),
  renameGroup: (id, name) => call('PATCH', `/api/account/groups/${enc(id)}`, { name }),
  deleteGroup: id => call('DELETE', `/api/account/groups/${enc(id)}`),
  addGroupMember: (id, principalId) => call('PUT', `/api/account/groups/${enc(id)}/members/${enc(principalId)}`, {}),
  removeGroupMember: (id, principalId) => call('DELETE', `/api/account/groups/${enc(id)}/members/${enc(principalId)}`),
  tokens: () => get('/api/account/tokens').then(d => list(d, 'tokens').map(normToken)),
  revokeToken: tokenId => call('DELETE', `/api/account/tokens/${enc(tokenId)}`),
  settings: () => get('/api/account/settings').then(d => d.settings || d),
  putSettings: changes => call('PUT', '/api/account/settings', changes),
  // C3 R3 scale-out (shared mode, org admins) -> {replicas: [{replica_id, live, ready, heartbeat_age_s, snapshot_versions,
  // last_sync_age_s, sync_lag_ms, sync_errors, key_fps, key_mismatch}], live_replicas, live_s}
  dataplane: () => get('/api/account/dataplane'),
  // Invoice reconciliation (admins): schema -> {providers: [{id, label, formats}], statuses, thresholds: {ok_pct, review_pct}, max_file_bytes};
  // reconcileImports -> {imports: [{import_id, provider, file_name, period_start, period_end, row_count, imported_by, imported_at}]};
  // reconcileImport({provider, filename, text}) -> the import; reconcileReport(id) -> {import, thresholds, rows, by_day, by_model, totals, counts, overall}
  reconcileSchema: () => get('/api/account/reconcile/schema'),
  reconcileImports: () => get('/api/account/reconcile/imports').then(d => list(d, 'imports')),
  reconcileImport: body => call('POST', '/api/account/reconcile/imports', body),
  reconcileReport: (id, query = '') => get(`/api/account/reconcile/imports/${enc(id)}${query}`),
  attribution: () => get('/api/account/attribution').then(d => list(d, 'totals')),
  // Slice 2 spec 7.1. -> {tools: [{asset_id, kind, name, description, namespace_id, namespace, catalog_id, catalog,
  // created_at, created_by, workspaces: [{id, name}], governs}], skipped: [asset_id]}
  tools: (query = '') => get(`/api/account/tools${query}`),
  // body: {namespace_id, kind: tool | mcp_server, name, description} -> {ok, asset_id, replicas?}
  registerTool: body => call('POST', '/api/account/tools', body),
  // -> {ok, replicas?}
  unregisterTool: assetId => call('DELETE', `/api/account/tools/${enc(assetId)}`),
  // -> {counts: [{workspace, tool, outcome, count, last_seen}], unregistered: [{tool, count, workspaces, last_seen}]}
  toolAccess: (days = 7) => get(`/api/account/tool-access${qs({ days })}`),
  // C3 R3 MCP gateway (shared mode). -> {servers: [{server_id, asset_id, name, endpoint, credential_ref,
  // credential_header, probe_ttl_s, status, approved_digest, observed_digest, observed_at, ...}]}
  mcpServers: () => get('/api/account/mcp-servers'),
  // body: {asset_id, endpoint, credential_ref?, credential_header?, probe_ttl_s?} -> {ok, server_id, probe}
  createMcpServer: body => call('POST', '/api/account/mcp-servers', body),
  // changes: endpoint, credential_ref, credential_header, probe_ttl_s -> {ok, reset, probe?, replicas?}
  updateMcpServer: (id, changes) => call('PATCH', `/api/account/mcp-servers/${enc(id)}`, changes),
  // -> {ok, replicas?}
  deleteMcpServer: id => call('DELETE', `/api/account/mcp-servers/${enc(id)}`),
  // -> {server_id, asset_id, name, status, approved_digest, observed_digest, approved, observed, diff}
  mcpSnapshot: id => get(`/api/account/mcp-servers/${enc(id)}/snapshot`),
  // Approves exactly this observed digest (409 snapshot_changed when it is no longer the newest) -> {ok, approved_digest, replicas?}
  approveMcpServer: (id, digest) => call('POST', `/api/account/mcp-servers/${enc(id)}/approve`, { digest }),
  // Probe again -> {ok, probe: observed | not_recorded | upstream_unavailable | upstream_credential_unavailable}
  probeMcpServer: id => call('POST', `/api/account/mcp-servers/${enc(id)}/probe`),
  // C3 R4 A2A gateway (shared mode). -> {agents: [{agent_id, asset_id, name, card_url, credential_ref,
  // credential_header, probe_ttl_s, status, approved_digest, observed_digest, observed_at, max_depth, delegation,
  // forward_identity, subject, task_limits, caller_rpm, caller_open_tasks, allow_binary_parts, upstream_auth,
  // caller: {enabled, credentials}, ...}], assets: [{asset_id, name, namespace, catalog, registered, workspaces}]}
  a2aAgents: (query = '') => get(`/api/account/a2a-agents${query}`),
  // body: {asset_id, card_url, credential_ref?, credential_header?, probe_ttl_s?, max_depth?, delegation?, ...}
  // -> {ok, agent_id, probe}
  createA2aAgent: body => call('POST', '/api/account/a2a-agents', body),
  // changes: any registration field -> {ok, reset, probe?, replicas?}; {disabled: bool} alone -> {ok, replicas?}
  updateA2aAgent: (id, changes) => call('PATCH', `/api/account/a2a-agents/${enc(id)}`, changes),
  deleteA2aAgent: id => call('DELETE', `/api/account/a2a-agents/${enc(id)}`),
  // -> {agent_id, asset_id, name, status, approved_digest, observed_digest, approved, observed, diff, signed}
  a2aCard: id => get(`/api/account/a2a-agents/${enc(id)}/card`),
  // Approves exactly this observed digest (409 card_changed when it is no longer the newest) -> {ok, approved_digest, replicas?}
  approveA2aAgent: (id, digest) => call('POST', `/api/account/a2a-agents/${enc(id)}/approve`, { digest }),
  // -> {ok, probe: observed | not_recorded | agent_unavailable | upstream_credential_unavailable}
  probeA2aAgent: id => call('POST', `/api/account/a2a-agents/${enc(id)}/probe`),
  // Enable as a caller (AG5) -> {ok, principal_id, client_id, client_secret}: the secret is shown once
  enableA2aCaller: (id, workspaces) => call('POST', `/api/account/a2a-agents/${enc(id)}/caller`, { enabled: true, workspaces }),
  // -> {ok, revoked, replicas?}
  disableA2aCaller: id => call('POST', `/api/account/a2a-agents/${enc(id)}/caller`, { enabled: false }),
  // -> {unregistered_tools: allow | withhold, updated_at, updated_by}
  toolPolicy: () => get('/api/account/tool-policy'),
  // -> {unregistered_tools, updated_at, updated_by, changed, replicas?}
  putToolPolicy: unregisteredTools => call('PUT', '/api/account/tool-policy', { unregistered_tools: unregisteredTools }),
  // Slice 4 spec 7.1 (window: period | 7d | 30d | 90d). -> {window, since, period, period_start, cost_rules_fail,
  // workspaces: [{workspace_id, name, status, spend_usd, spend_micros, requests, cache_savings_usd,
  // compression_savings_usd, unpriced_requests, forecast_micros, period_spend_micros, warned, blocked, budget: null |
  // {limit_usd, warn_pct, enforce, period, updated_at, updated_by, status}, daily: [{day, spend_usd, requests,
  // cache_savings_usd}]}], unattributed: {...figures, daily}, totals: {...figures,
  // forecast_micros, forecast_usd} (the sum of every workspace's forecast_micros)}
  cost: (window = 'period') => get(`/api/account/cost${qs({ window })}`),
  // -> the row's figures plus {principals: [{principal_id, ...}], models: [{model, ...}], daily, reconciliation:
  // {period, ledger_usd, ledger_micros, ledger_requests, replicas, usage_usd, usage_micros, diff_pct}}
  costWorkspace: (ws, window = 'period') => get(`/api/account/cost/${enc(ws)}${qs({ window })}`),
  // -> {period, cost_rules_fail, budgets: [{workspace_id, name, workspace_status: active | archived, limit_usd,
  // warn_pct, enforce, period, updated_at, updated_by, budget_status: budget.rs status}]}
  budgets: () => get('/api/account/budgets'),
  // body: {limit_usd: "500.00", warn_pct, enforce: warn | block} -> the stored budget + applies_within_s
  putBudget: (ws, body) => call('PUT', `/api/account/budgets/${enc(ws)}`, body),
  // -> {ok, applies_within_s}
  deleteBudget: ws => call('DELETE', `/api/account/budgets/${enc(ws)}`),
  // -> {period, department_budgets: [{department_id, name, limit_usd, warn_pct, enforce, updated_at, updated_by, budget_status:
  // {has_budget, limit_usd, spent_usd, headroom_usd, status, allocated_usd, allocatable_usd, over_allocated}}], options: {enforce}}
  departmentBudgets: () => get('/api/account/department-budgets'),
  // body: {limit_usd: "500.00", warn_pct, enforce} (organization admins only) -> the stored budget + applies_within_s
  putDepartmentBudget: (dep, body) => call('PUT', `/api/account/department-budgets/${enc(dep)}`, body),
  deleteDepartmentBudget: dep => call('DELETE', `/api/account/department-budgets/${enc(dep)}`),
  // -> {kinds, org, departments: [{id, name}], workspaces: [{id, name, department_id}]}: what the viewer may administer
  scopeOptions: () => get('/api/account/scope-options'),
  // -> {cost_rules_fail: open | closed, updated_at, updated_by}
  costSettings: () => get('/api/account/cost-settings'),
  // -> {changed, cost_rules_fail, updated_at, updated_by, applies_within_s}
  putCostSettings: mode => call('PUT', '/api/account/cost-settings', { cost_rules_fail: mode }),
  // C3 R3 Databricks mirror (shared mode). A connector: {connector_id, name, host, client_id, client_secret_ref (a
  // reference, never a secret), catalog_id, enabled, sync_interval_s, sync_deadline_s, status: never | ok | stale |
  // error, last_sync_at, last_error_code, syncing, next_sync_at}.
  connectors: () => get('/api/account/connectors').then(d => list(d, 'connectors')),
  // body: {name, host, client_id, client_secret_ref, sync_interval_s?, sync_deadline_s?} -> {ok, connector}
  createConnector: body => call('POST', '/api/account/connectors', body),
  // patch: any of name, host, client_id, client_secret_ref, enabled, sync_interval_s, sync_deadline_s -> {ok, connector}
  updateConnector: (id, patch) => call('PATCH', `/api/account/connectors/${enc(id)}`, patch),
  // Removes the connector and the catalog it mirrored. -> {ok, replicas?}
  deleteConnector: id => call('DELETE', `/api/account/connectors/${enc(id)}`),
  // Runs a sync now (it can take minutes). -> {outcome: ok | stale | error, error_code, run_id, ...}; 409 when busy
  syncConnector: id => call('POST', `/api/account/connectors/${enc(id)}/sync`),
  // -> [{run_id, started_at, finished_at, outcome, error_code, nodes_*, grants_*, labels_* (added / changed /
  // removed), nodes_skipped, notes}]
  connectorRuns: (id, limit = 20) => get(`/api/account/connectors/${enc(id)}/runs${qs({ limit })}`).then(d => list(d, 'runs')),
  // -> {unmatched: [{principal, kind, grant_count, reason, seen_at}], truncated}
  connectorUnmatched: id => get(`/api/account/connectors/${enc(id)}/unmatched`),
  // CapMesh registry (shared mode, org admins; docs/capmesh-integration.md). The token is only a reference.
  // -> {registry: {registry_id, url, token_ref, capmesh_org, interval_s, max_stale_s, enabled, allow_degraded, mappings,
  // version} | null, options}
  capmesh: () => get('/api/account/capmesh'),
  // body: {expected_version?, url, token_ref, capmesh_org, interval_s, max_stale_s, enabled, allow_degraded, mappings}
  putCapmesh: body => call('PUT', '/api/account/capmesh', body),
  syncCapmesh: () => call('POST', '/api/account/capmesh/sync'),
  capmeshStatus: () => get('/api/account/capmesh/status'),
  // -> {capabilities: [...], status, options}
  capmeshCapabilities: (query = '') => get(`/api/account/capmesh/capabilities${query}`),
  capmeshDepartmentCapabilities: id => get(`/api/account/departments/${enc(id)}/capmesh/capabilities`),
  capmeshUsedBy: assetId => get(`/api/account/capmesh/capabilities/${enc(assetId)}/used-by`),
  // C3 R3 gateways (Portkey / LiteLLM, shared mode, org admins). A gateway: the registration fields plus {gateway_id,
  // org_id, keys: [{token_id, prefix, name, workspace_id, expires_at, last_used_at, status}], workspace_keys, relays}.
  gateways: () => get('/api/account/gateways').then(d => list(d, 'gateways')),
  createGateway: body => call('POST', '/api/account/gateways', body),
  updateGateway: (id, patch) => call('PATCH', `/api/account/gateways/${enc(id)}`, patch),
  deleteGateway: id => call('DELETE', `/api/account/gateways/${enc(id)}`),
  // body: {workspace_id, name, expires_days?} -> {token, token_id, prefix, expires_at}: the token is shown once
  issueGatewayKey: (id, body) => call('POST', `/api/account/gateways/${enc(id)}/keys`, body),
  revokeGatewayKey: (id, tokenId) => call('DELETE', `/api/account/gateways/${enc(id)}/keys/${enc(tokenId)}`),
  gatewayWorkspaceKey: (id, ws) => get(`/api/account/gateways/${enc(id)}/workspace-keys/${enc(ws)}`),
  putGatewayWorkspaceKey: (id, ws, body) => call('PUT', `/api/account/gateways/${enc(id)}/workspace-keys/${enc(ws)}`, body),
  deleteGatewayWorkspaceKey: (id, ws) => call('DELETE', `/api/account/gateways/${enc(id)}/workspace-keys/${enc(ws)}`),
  // -> {gateway_id, kind, snippets: [{direction, target, format, text, placeholders}]}
  gatewaySnippet: id => get(`/api/account/gateways/${enc(id)}/config-snippet`),
  // -> {window, gateways: [{gateway_id, name, kind, outbound, inbound, runs, truncated}]}
  reconciliation: (window = 'period') => get(`/api/account/cost/reconciliation${qs({ window })}`),
  // the same for one gateway, its runs carrying discrepancies
  gatewayReconciliation: (id, window = 'period') => get(`/api/account/cost/reconciliation/${enc(id)}${qs({ window })}`),
  // -> 202 {job_id, status: running}; 409 reconcile_running; follow it with reconcileStatus
  reconcileGateway: id => call('POST', `/api/account/gateways/${enc(id)}/reconcile`),
  reconcileStatus: id => get(`/api/account/gateways/${enc(id)}/reconcile`),
  // C3 R3 identity. -> {settings: {provider_name, issuer, client_id, client_secret_ref, scopes, sso_enabled,
  // scim_token_active, updated_at, updated_by}} (a secret value is never returned)
  identitySettings: () => get('/api/account/identity/settings').then(d => d.settings || d),
  // changes: any of provider_name, issuer, client_id, client_secret_ref, scopes, sso_enabled -> {changed, settings}
  identityPutSettings: changes => call('PUT', '/api/account/identity/settings', changes),
  identityGroupMappings: () => get('/api/account/identity/group-mappings').then(d => list(d, 'group_mappings')),
  identityPutGroupMapping: (group, workspace, wsRole) =>
    call('PUT', `/api/account/identity/group-mappings/${enc(group)}/${enc(workspace)}`, { ws_role: wsRole }),
  identityDeleteGroupMapping: (group, workspace) =>
    call('DELETE', `/api/account/identity/group-mappings/${enc(group)}/${enc(workspace)}`),
  identityRoleMappings: () => get('/api/account/identity/role-mappings').then(d => list(d, 'role_mappings')),
  identityPutRoleMapping: (group, role) => call('PUT', `/api/account/identity/role-mappings/${enc(group)}`, { role }),
  identityDeleteRoleMapping: group => call('DELETE', `/api/account/identity/role-mappings/${enc(group)}`),
  // Phase D. changes: {ws_set, ws_remove, role_set, role_remove} (the draft; nothing is saved) -> {counts, rows, limit, truncated, partial}
  identityPreviewMappings: changes => call('POST', '/api/account/identity/mappings/preview', changes),
  // -> {counts: {total, by_kind}, rows, limit, truncated, partial}
  identityDrift: () => get('/api/account/identity/drift'),
  // -> {token}: shown once, never readable again
  identityScimToken: () => call('POST', '/api/account/identity/scim-token'),
  // Automatic identity (directory sync). config -> {config, state, mappings, schedule, schema, secret_hint}; the secret is only a reference
  autoIdentityConfig: () => get('/api/account/identity/auto/config'),
  autoIdentityPutConfig: changes => call('PUT', '/api/account/identity/auto/config', changes),
  // -> {ok, steps: [{step, ok, error?, message?}]}
  autoIdentityTest: () => call('POST', '/api/account/identity/auto/test'),
  // -> {groups: [{id, display_name}], error?, message?}
  autoIdentityGroups: q => get(`/api/account/identity/auto/groups${qs({ q })}`),
  // -> {ok, applied, plan: {identities, groups, grants, skipped, notes, summary, cap, applyable, truncated}, error?, message?}
  autoIdentityPreview: () => call('POST', '/api/account/identity/auto/preview'),
  autoIdentityApply: confirm => call('POST', '/api/account/identity/auto/apply', { confirm: !!confirm }),
  autoIdentityRuns: () => get('/api/account/identity/auto/runs'),
  autoIdentityMappings: () => get('/api/account/identity/auto/mappings').then(d => list(d, 'mappings')),
  autoIdentityPutMapping: m => call('POST', '/api/account/identity/auto/mappings', m),
  autoIdentityDeleteMapping: id => call('DELETE', `/api/account/identity/auto/mappings/${enc(id)}`),
  identityBreakGlass: () => get('/api/account/identity/break-glass').then(d => list(d, 'break_glass')),
  identityPutBreakGlass: username => call('PUT', `/api/account/identity/break-glass/${enc(username)}`),
  identityDeleteBreakGlass: username => call('DELETE', `/api/account/identity/break-glass/${enc(username)}`),
  identityServicePrincipals: () => get('/api/account/identity/service-principals').then(d => list(d, 'service_principals')),
  // -> {principal_id, client_id, client_secret}: the secret is shown once
  identityCreateServicePrincipal: (name, owner) => call('POST', '/api/account/identity/service-principals', { name, ...(owner ? { owner_principal_id: owner } : {}) }),
  // name (or, with '', clear) the accountable user of a service principal; the server decides who may be named
  identitySetServicePrincipalOwner: (principalId, owner) => call('PUT', `/api/account/identity/service-principals/${enc(principalId)}/owner`, { owner_principal_id: owner || null }),
  identityRevokeServicePrincipal: clientId => call('DELETE', `/api/account/identity/service-principals/${enc(clientId)}`),
}

// ---- Effective access (Phase A, org admins, shared mode; both answer 404 in local mode) ----

export const accessApi = {
  // -> {user, name, kind, status, org_role: {role, source, managed}, mode, groups: [{id, name}], nodes: [...], credentials: [...]}
  userAccess: id => get(`/api/account/users/${enc(id)}/access`),
  // -> {roles: [{role, ceiling, permissions}], actions: [...], delegated_roles, delegated_actions}
  roles: () => get('/api/account/roles'),
}

// ---- Access reviews, export and history (Phase E; reviews answer 404 in local mode) ----

export const reviewsApi = {
  // -> {reviews: [{id, name, scope_kind, scope_id, status, due_at, created_by, created_at, closed_at, progress: {total, decided, pending, remove}}]}
  list: () => get('/api/account/access-reviews').then(d => list(d, 'reviews')),
  // body: {name, scope_kind: org|department|workspace, scope_id, due_at?} -> {review}
  create: body => call('POST', '/api/account/access-reviews', body),
  // -> {review, items: [{id, principal_id, node_kind, node_id, role, source, decision, decided_by, decided_at, applied, note, outcome}]}
  get: id => get(`/api/account/access-reviews/${enc(id)}`),
  // decision: keep | remove -> {item, review}
  decide: (id, itemId, decision, note) => call('PUT', `/api/account/access-reviews/${enc(id)}/items/${enc(itemId)}`,
    note ? { decision, note } : { decision }),
  // -> {review, counts: {pending, keep, remove, total}, pending: [item ids]}
  close: id => call('POST', `/api/account/access-reviews/${enc(id)}/close`),
  // dry run -> {dry_run: true, revocations, needs_idp_change, not_removable, skipped}; real -> {results, review, items}
  plan: id => call('POST', `/api/account/access-reviews/${enc(id)}/apply`, { dry_run: true }),
  apply: id => call('POST', `/api/account/access-reviews/${enc(id)}/apply`, {}),
}

export const historyApi = {
  // -> {rows: [{id, when, actor, action, stage, subject, node, before, after, detail}], limit, truncated}
  history: (principal, limit) => get(`/api/account/access-history${qs({ principal, limit })}`),
  // the CSV as a Blob (a download is not JSON, so it cannot go through call())
  exportCsv: async () => {
    const r = await apiFetch('/api/account/access-report?format=csv')
    if (!r.ok) throw new ApiError(`HTTP ${r.status}`, r.status)
    return r.blob()
  },
}

// ---- The consolidated Users page (admin; both install modes unless noted) ----

export const usersApi = {
  // -> {users: [{id, name, kind, role, source, managed, active, last_sign_in, mfa, credentials, reaches, created_at, local}],
  //     summary: {...}, instance: {api_key, push_token}, truncated}
  list: () => get('/api/admin/users'),
  // local mode -> {user, org_role, status, nodes: [{id, kind, name, parent, level, source, capped}], reaches, credentials, instance, mfa}
  access: id => get(`/api/admin/users/${enc(id)}/access`),
  // local mode -> {rows: [{id, when, actor, action, stage, direction, subject, detail}], truncated, window_days}
  history: id => get(`/api/admin/users/${enc(id)}/history`),
  // -> {username, role, password}: the one-time password is in this answer only
  create: (username, role) => call('POST', '/api/auth/users', { username, role, generate_password: true }),
}

// ---- R1 routes the Account console reuses ----

export const r1Api = {
  tree: () => get('/api/catalog/tree').then(d => list(d, 'nodes')),
  users: () => get('/api/auth/users').then(d => list(d, 'users')),
  // body: {role} and/or {active}. The server refuses to demote or disable the last active admin (its message is the error).
  updateUser: (username, body) => call('PATCH', `/api/auth/users/${enc(username)}`, body),
  // -> {password}: a new one-time password for a local account, in this one response only (org admins)
  resetPassword: username => call('POST', `/api/auth/users/${enc(username)}/password-reset`),
  grants: scope => get(`/api/admin/catalog/grants${qs({ scope })}`).then(d => list(d, 'grants')),
  setGrant: (principal, scope, privilege) => call('PUT', '/api/admin/catalog/grants', { principal, scope, privilege }),
  revokeGrant: (principal, scope) => call('DELETE', `/api/admin/catalog/grants${qs({ principal, scope })}`),
  createCatalog: name => call('POST', '/api/admin/catalog/catalogs', { name }),
  createNamespace: (catalogId, name) => call('POST', '/api/admin/catalog/namespaces', { catalog_id: catalogId, name }),
  // Any asset kind but tool / mcp_server (those go through accountApi.registerTool). -> {ok, id}
  createAsset: ({ namespace_id, kind, name, description }) =>
    call('POST', '/api/admin/catalog/assets', { namespace_id, kind, name, description }),
  // query: the scope filter's `?workspace=..&department=..` (the rows then carry the workspaces and departments they are about)
  audit: (limit = 200, query = '') => get(`/api/audit?limit=${limit}${query ? '&' + query.replace(/^\?/, '') : ''}`).then(d => list(d, 'entries')),
}

// ---- Prompt registry (Confident AI parity Task 10; routes: python/context_compiler/prompt_api.py) ----
// Requests are built by ds/prompts.js promptRequest (every write carries `base`). Only `resolve` returns the prompt text. A refusal
// is an ApiError whose `status` and `body.error` ds/prompts.js errorText turns into words.
const promptCall = (op, args) => { const r = promptRequest(op, args); return call(r.method, r.path, r.body) }
export const promptsApi = {
  schema: () => promptCall('schema'),
  // -> {prompts: [{prompt_id, name, namespace_id, versions?, labels?, can_manage}], can_manage}: can_manage is the server's own `manage` decision
  list: namespace => promptCall('list', { namespace }).then(d => ({ prompts: list(d, 'prompts'), can_manage: !!d && d.can_manage === true })),
  create: (namespace, name, mode) => promptCall('create', { namespace, name, mode }),
  detail: (namespace, name) => promptCall('detail', { namespace, name }),
  addVersion: (namespace, name, template, base) => promptCall('addVersion', { namespace, name, template, base }),
  // reference mode: the hash and variables the owner's CI computed; never text
  reportVersion: (namespace, name, content_hash, variables, ref_label, base) => promptCall('reportVersion', { namespace, name, content_hash, variables, ref_label, base }),
  setLabel: (namespace, name, label, version, base) => promptCall('setLabel', { namespace, name, label, version, base }),
  rollback: (namespace, name, label, to, base) => promptCall('rollback', { namespace, name, label, to, base }),
  resolve: (namespace, name, version) => promptCall('resolve', { namespace, name, version }),
}

// ---- The Catalog Explorer's reads (slice 3 spec 5) ----

// The tree read in flight, by epoch: the shell (selector, search) and the explorer read it at the same moment, and
// one answer serves both. A new scope or workspace (a new epoch) starts its own read.
let treeInFlight = null

export const catalogApi = {
  // -> [{id, name, kind, parent, privilege}]: the nodes the request may browse (in a workspace: its bound catalogs).
  // `fresh`: after a write, never join a read that started before it.
  tree: ({ fresh = false } = {}) => {
    const epoch = scope.epoch
    if (!fresh && treeInFlight && treeInFlight.epoch === epoch) return treeInFlight.p
    const p = get('/api/catalog/tree').then(d => { setScopeInfo(d && d.scope ? d.scope : null); return list(d, 'nodes') })
    const entry = { epoch, p }
    treeInFlight = entry
    const settle = () => { if (treeInFlight === entry) treeInFlight = null }
    p.then(settle, settle)
    return p
  },
  // -> {node, path, children, readable, effective, summary, assets, can_manage, access, child_summaries}
  node: id => get(`/api/catalog/nodes/${enc(id)}`),
  // -> {asset: {id, kind, name, description, namespace_id, created_at, created_by}, path, effective, access,
  // can_manage, governs}
  asset: id => get(`/api/catalog/assets/${enc(id)}`),
  // What my agents use -> {rows, health, findings, filter_counts, filters, constants, window_days, traffic, register_namespace, cost_basis}
  // (Rust usage_registry decides every row, status and count).
  // `node` (an org_, cat_ or ns_ id) narrows it to the registrations under that node (docs/api/catalog.md).
  registry: (kind, node) => get(`/api/catalog/registry${qs({ kind, node })}`),
  // Catalog health strip -> {tiles: [{key, label, recorded, num, den, pct, failing, filter, link}], registered, filter_counts, traffic, window_days}
  health: node => get(`/api/catalog/health${qs({ node })}`),
  // The level picker -> {levels: [{level, label, nodes: [{id, name, level, parent, assets, namespaces, readable, subtitle}]}], selected, default, path, found}
  levels: node => get(`/api/catalog/levels${qs({ node })}`),
  // "Rolled up from below" -> {node, child_level, rows: [{id, name, level, assets, subtitle, tiles, severity, impact: {summary, ...}}], unattributed}
  rollup: node => get(`/api/catalog/rollup${qs({ node })}`),
  // -> {locks: [{node_id, node_name, key, mandatory, overridable_to, set_by, set_s}], keys: [{key, label, options}], levels: [{level, label}]}
  policyLocks: node => get(`/api/catalog/policy-locks${qs({ node })}`),
  setPolicyLock: body => call('PUT', '/api/admin/catalog/policy-locks', body),
  deletePolicyLock: (nodeId, key) => call('DELETE', `/api/admin/catalog/policy-locks${qs({ node_id: nodeId, key })}`),
  // Policy exceptions -> {scope: 'all'|'own', exceptions: [{id, asset_id, key, label, reason, requested_by, expires_s, status, state, days_left, ...}]}
  exceptions: ({ assetId, status } = {}) => get(`/api/policy/exceptions${qs({ asset_id: assetId, status })}`),
  requestException: body => call('POST', '/api/policy/exceptions', body),
  decideException: (id, action, note) => call('POST', `/api/policy/exceptions/${enc(id)}/${action}`, note ? { note } : {}),
  // -> {asset: {id, kind, name}, settings: [{key, label, value, rule, options, set_by, lock}], governance_available, note, exceptions}
  effectivePolicy: id => get(`/api/catalog/assets/${enc(id)}/effective-policy`),
  // An existing write the registry buttons call ({method, path, body} from ds/registryView.rowActions).
  registryWrite: ({ method, path, body }) => call(method, path, body === null ? undefined : body),
  // `query`: ds/explorer searchRequest()'s string. -> {nodes: [{id, name, kind, parent}], assets: [{id, kind, name,
  // namespace_id, catalog_id, path}], truncated}
  search: query => get(`/api/catalog/search?${query}`),
  // -> [{principal, principal_kind, scope, scope_name, scope_kind, privilege, granted_by, granted_at, inherited}]
  grants: id => get(`/api/catalog/nodes/${enc(id)}/grants`).then(d => list(d, 'grants')),
  // Level home figures -> {readable, spend_daily: [{day, usd}] (14 days, oldest first), budgets: {schema_id: monthly_usd}, guard: {days, warnings, blocks, runs, run_ids, by_rule: [{kind, action, count, runs, run_ids}]}|null}
  home: id => get(`/api/catalog/nodes/${enc(id)}/home`),
}

// "Revoked on all proxies" or "Pending on m proxies…" from a revoke or removal answer (spec 6.4).
// pending -1: the server could not read the acknowledgements (the write is committed; the proxies' state is unknown).
export function replicasMessage(d, done = 'Revoked on all proxies') {
  const pending = Number(d && d.replicas && d.replicas.pending) || 0
  if (pending < 0) return 'Saved; proxy acknowledgements could not be read'
  return pending > 0 ? `Pending on ${pending} ${pending === 1 ? 'proxy' : 'proxies'}…` : done
}

// aq login (device flow): POST /api/oauth/device/approve {user_code, workspace_id?, approve} -> {ok}
export const deviceApi = {
  answer: body => call('POST', '/api/oauth/device/approve', body),
}

// ---- Delegated administration (D-E1, shared mode) ----
// The server decides every appointment in Rust; these only carry it. `base` is '/api/account/delegations' or
// '/api/account/departments/<id>/delegations'.
export const delegationApi = {
  myScopes: () => get('/api/account/me/scopes'),
  org: () => get('/api/account/delegations?scope_kind=org'),
  department: id => get(`/api/account/departments/${enc(id)}/delegations`),
  application: id => get(`/api/account/delegations?application_id=${enc(id)}`),
  grant: (base, body) => call('POST', base, body),
  revoke: (base, id) => call('DELETE', `${base}/${enc(id)}`),
}

// E1b auditor views (read-only, filtered to the caller's audit scope on the server).
export const auditorApi = {
  configHistory: (limit = 200) => get(`/api/audit/config-history?limit=${limit}`),
  wouldDeny: (days = 7) => get(`/api/audit/would-deny?days=${days}`),
  evaluationEvidence: (days = 30) => get(`/api/audit/evaluation-evidence?days=${days}`),
}

// ---- Custom roles and their assignments (access plan phase C; org admins, shared mode; 404 in local mode) ----

export const customRolesApi = {
  // -> {roles: [{id, name, slug, description, level, actions, version, assignments, ...}], builtin: [{id, name, level,
  //    summary, assignable, actions}], actions: [{id, summary, level, eligible, reason}], levels: [...]}
  list: () => get('/api/account/custom-roles'),
  // body: {name, description, level, actions} -> {ok, role}. A refusal's message is the reason code.
  create: body => call('POST', '/api/account/custom-roles', body),
  update: (id, body) => call('PUT', `/api/account/custom-roles/${enc(id)}`, body),
  remove: id => call('DELETE', `/api/account/custom-roles/${enc(id)}`),
  // -> [{id, role_id, role_name, level, principal_id, principal_name, principal_kind, node_kind, node_id, node_name,
  //    assigned_by, assigned_at}]
  assignments: ({ roleId, principalId } = {}) => get(`/api/account/role-assignments${qs({ role_id: roleId, principal_id: principalId })}`).then(d => list(d, 'assignments')),
  // body: {role_id, principal_id, node_kind, node_id} -> {ok, assignment}
  assign: body => call('POST', '/api/account/role-assignments', body),
  unassign: id => call('DELETE', `/api/account/role-assignments/${enc(id)}`),
  // Role-based views (custom roles v2). schema: {capabilities, presets, levels, groups, density, profile, metrics, surfaces}.
  schema: () => get('/api/account/role-schema'),
  // v2 body: {name, description, level, capabilities, owner, profile, expected_version, note} -> {ok, role, diff?, impact?}
  createV2: body => call('POST', '/api/account/custom-roles', body),
  updateV2: (id, body) => call('PUT', `/api/account/custom-roles/${enc(id)}`, body),
  // a dry run of the save: -> {ok, diff, impact} (nothing written)
  impact: (id, body) => call('POST', `/api/account/custom-roles/${enc(id)}/impact`, body),
  history: id => get(`/api/account/custom-roles/${enc(id)}/history`).then(d => list(d, 'versions')),
  revert: (id, version, expectedVersion) => call('POST', `/api/account/custom-roles/${enc(id)}/revert`, expectedVersion ? { version, expected_version: expectedVersion } : { version }),
  archive: id => call('POST', `/api/account/custom-roles/${enc(id)}/archive`, {}),
  restore: id => call('POST', `/api/account/custom-roles/${enc(id)}/restore`, {}),
}

// The signed-in person's role view (shared mode, flag on): pages, navigation, landing, profile, preview. -> the body, or throws.
export const roleViewApi = { me: () => get('/api/me/view') }
