import { ownerSortText } from './ownerChip.js'
// The Applications list, agents and proposals in words and rows. Pure, so node --test covers what the page shows.
// The shapes are the server's (python/context_compiler/application_api.py): GET applications -> {applications: [{...,
// usage: {runs, last_used, cost_usd, requests}}]}, GET application-proposals -> {proposals: [...]}, GET
// applications/{id}/agents -> {agents: [{agent, registered, runs, requests, cost_usd}]}, GET applications/{id}/runs ->
// {runs: [{run_id, attributed_at, cost_usd, requests}]}. Who may register or approve is decided by the server; this only
// hides the buttons from people it would refuse.

import { fmtTime } from './format.js'

export const EMPTY_USAGE = { runs: 0, last_used: null, cost_usd: 0, requests: 0 }

export function fmtSpend(n) {
  const v = Number(n)
  if (!Number.isFinite(v)) return '-'
  if (v === 0) return '$0.00'
  if (v < 0.01) return '<$0.01'
  return `$${v.toFixed(2)}`
}

export function fmtWhen(iso) {
  if (!iso) return 'never'
  return fmtTime(iso, { year: true, empty: '-' })   // the viewer's time zone, named (ds/format.js)
}

/** A workspace admin: the installation admin, or the caller's ws_role in this workspace (from GET /api/workspaces). */
export function isWorkspaceAdmin(user, workspaces, workspace) {
  if (user?.role === 'admin') return true
  const mine = Array.isArray(workspaces) ? workspaces.find(w => w && w.id === workspace) : null
  return mine?.ws_role === 'admin'
}

/** Flat, sortable rows for the list table (a missing usage block reads as zero). */
export function applicationRows(apps) {
  return (Array.isArray(apps) ? apps : []).map(a => {
    const u = { ...EMPTY_USAGE, ...(a.usage || {}) }
    return {
      id: a.application_id, name: a.name, environment: a.environment, status: a.status,
      runs: u.runs, last_used: u.last_used || '', cost_usd: u.cost_usd, requests: u.requests,
      agents_count: a.agents && typeof a.agents === 'object' ? Object.keys(a.agents).length : 0, app: a,
    }
  })
}

export const pendingProposals = list => (Array.isArray(list) ? list : []).filter(p => p && p.state === 'pending')

export const APPROVE_EXPLAIN = 'Approving registers this application in the workspace under the built-in Embedded SDK profile, with embedded connection. It does not grant access to anything: an administrator still grants resource access and use-list entries afterwards.'
export const DISMISS_EXPLAIN = 'Dismissing hides this proposal. Nothing is registered, and it is not blocked from being reported again.'
export const REGISTER_EXPLAIN = 'Registering adds this agent to the application\'s configuration so it can carry its own settings, such as evaluation metrics. It does not change what the agent is allowed to use.'

/** The agents table rows: registered or discovered, with the run and spend numbers the server computed. `shared` is the
 *  number of OTHER applications that run the same workspace agent. */
export function agentRows(data) {
  return (data?.agents || []).map(a => ({
    id: a.agent, agent: a.agent, state: a.registered ? 'registered' : 'discovered',
    runs: a.runs || 0, requests: a.requests || 0, cost_usd: a.cost_usd || 0,
    owner: a.owner || '', shared: Math.max(0, (a.applications_count || 0) - (a.registered ? 1 : 0)),
  }))
}

// The workspace agent registry (GET agent-registry -> {agents: [{name, owner, model, tools, applications: [{application_id,
// name, environment}], usage: {runs, requests, cost_usd}}]}; GET agent-registry/{name} adds, per application, `linked` and
// `usage: {runs, requests, cost_usd, share_pct}`). An agent is one workspace identity linked to many applications.

/** Rows for the workspace agents table. */
export function registryRows(data) {
  return (data?.agents || []).map(a => ({
    id: a.name, name: a.name, owner: a.owner || '', owner_chip: a.owner_chip || null, ownerText: ownerSortText(a.owner_chip) || a.owner || '', model: a.model || '',
    apps: (a.applications || []).map(x => x.name).join(', '), apps_count: (a.applications || []).length,
    runs: a.usage?.runs || 0, requests: a.usage?.requests || 0, cost_usd: a.usage?.cost_usd || 0,
  }))
}

/** Per-application usage rows of one agent, largest share first (the server already split them). */
export function splitRows(detail) {
  return (detail?.applications || []).map(a => ({
    id: a.application_id, application: a.environment ? `${a.name} / ${a.environment}` : a.name, linked: a.linked !== false,
    runs: a.usage?.runs || 0, requests: a.usage?.requests || 0, cost_usd: a.usage?.cost_usd || 0, share_pct: a.usage?.share_pct || 0,
  })).sort((x, y) => y.share_pct - x.share_pct || x.application.localeCompare(y.application))
}

/** Applications an admin can still link the agent to (the dropdown options): active and not linked yet. */
export function linkableApplications(apps, detail) {
  const taken = new Set((detail?.applications || []).filter(a => a.linked !== false).map(a => a.application_id))
  return (Array.isArray(apps) ? apps : []).filter(a => a && a.status !== 'disabled' && !taken.has(a.application_id))
}

export const REGISTRY_EXPLAIN = 'An agent is a workspace identity: one name, one owner, one history. Link it to every application that runs it. Usage is recorded per run, so a shared agent\'s spend splits by the application that ran it.'

/** One sentence under the agents table: how many were seen but are not registered, and how much history was read. */
export function agentsNote(data) {
  const rows = agentRows(data)
  const discovered = rows.filter(r => r.state === 'discovered').length
  if (!rows.length) return 'No agent has run under this application yet. Agents appear here once a run is attributed to it.'
  const read = data?.runs_read != null ? ` Read from the ${data.runs_read} most recent attributed runs.` : ''
  return `${discovered ? `${discovered} discovered ${discovered === 1 ? 'agent is' : 'agents are'} not registered yet.` : 'Every agent seen is registered.'}${read}`
}

// ---- form choices (dropdowns, with a custom value where the server accepts any id) -------------------------------------
// The server accepts any environment / agent id that matches the id pattern (application_store.ID); the usual ones are
// offered as a dropdown and "Other" opens a text field for the rest.
export const ID_PATTERN = /^[A-Za-z0-9_.-]{1,64}$/
export const ENVIRONMENTS = ['development', 'staging', 'production']

/** Environment options: the three usual ones first, then any other environment already registered in this workspace. */
export function environmentChoices(apps) {
  const seen = new Set(ENVIRONMENTS)
  const extra = []
  for (const a of apps || []) if (a && typeof a.environment === 'string' && a.environment && !seen.has(a.environment)) { seen.add(a.environment); extra.push(a.environment) }
  return [...ENVIRONMENTS, ...extra.sort()]
}
/** The environment problem (the server's rule: id pattern, at most 48 characters), or ''. */
export const environmentProblem = (env) => (typeof env === 'string' && ID_PATTERN.test(env) && env.length <= 48 ? '' : 'Use letters, digits, dot, dash or underscore (at most 48).')

/** Agent ids offered for an application: the workspace registry's agents, then the agents seen in this application's runs
 *  (registered or discovered), then those already in its saved settings. Sorted, unique, only valid ids. */
export function agentChoices(registry, appAgents, configured) {
  const names = new Set()
  for (const a of (registry && registry.agents) || []) if (a && a.name) names.add(a.name)
  for (const a of (appAgents && appAgents.agents) || []) if (a && a.agent) names.add(a.agent)
  for (const k of Object.keys(configured && typeof configured === 'object' && !Array.isArray(configured) ? configured : {})) names.add(k)
  return [...names].filter(n => ID_PATTERN.test(n)).sort()
}

// ---- evaluation limits: structured inputs over the same JSON the textarea holds (Rust validates on save) ----------------
export const LIMITS = {
  sample_rate: { label: 'Sampling rate', min: 0, max: 1, step: 0.01, help: 'Share of runs evaluated, 0 to 1.' },
  budget_usd: { label: 'Evaluation budget (USD)', min: 0, max: 1000000, step: 0.5, help: 'Spending limit for evaluation, 0 to 1,000,000.' },
}
/** The evaluation block's limit values as strings for the inputs ('' = inherit), or null when the JSON is not an object. */
export function readLimits(json) {
  let c
  try { c = JSON.parse(json) } catch { return null }
  if (!c || Array.isArray(c) || typeof c !== 'object') return null
  const ev = c.evaluation && typeof c.evaluation === 'object' && !Array.isArray(c.evaluation) ? c.evaluation : {}
  const out = {}
  for (const k of Object.keys(LIMITS)) out[k] = Number.isFinite(ev[k]) ? String(ev[k]) : ''
  return out
}
/** The JSON after setting one limit. '' removes it (inherit). An out-of-range or non-numeric value returns null (no change). */
export function writeLimit(json, key, raw) {
  const spec = LIMITS[key]
  let c
  try { c = JSON.parse(json) } catch { return null }
  if (!spec || !c || Array.isArray(c) || typeof c !== 'object') return null
  const evaluation = { ...(c.evaluation && typeof c.evaluation === 'object' && !Array.isArray(c.evaluation) ? c.evaluation : {}) }
  if (raw === '' || raw == null) delete evaluation[key]
  else {
    const n = Number(raw)
    if (!Number.isFinite(n) || n < spec.min || n > spec.max) return null
    evaluation[key] = n
  }
  return JSON.stringify({ ...c, evaluation }, null, 2)
}

/** Read a response body without assuming JSON: a proxy or a crash can answer with HTML or nothing. */
export async function readBody(response) {
  let raw = ''
  try { raw = await response.text() } catch { return { data: null, raw: '' } }
  try { return { data: raw ? JSON.parse(raw) : null, raw } } catch { return { data: null, raw } }
}
/** The message of a failed response: the server's `error`, else the HTTP status. */
export const failureMessage = (status, data) => (data && typeof data.error === 'string' && data.error) || `HTTP ${status}`
