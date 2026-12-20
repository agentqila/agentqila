// The application use list in words and rows: which tools, MCP servers and skills an application's agents may use.
// Pure, so node --test covers what the Applications page shows. Nothing here decides access: verdicts, the effective
// set, the modes and the reason codes come from the server, which asks Rust (cc_catalog::use_list).

import { provenanceBadge } from './capmesh.js'

export const TABS = [
  { id: 'agents', label: 'Agents' },
  { id: 'tool', label: 'Tools' },
  { id: 'mcp_server', label: 'MCP servers' },
  { id: 'skill', label: 'Skills' },
]

// Reason codes of the use list, in a few words.
export const USE_REASONS = {
  use_list_empty: 'the application has no grants (an empty list allows nothing)',
  not_in_use_list: 'not granted to the application',
  agent_narrowed: 'removed for this agent',
  cross_workspace: 'application of another workspace',
  cross_org: 'application of another organization',
  capability_suspended: 'suspended in CapMesh (denied in observe and enforce)',
  capability_withdrawn: 'withdrawn in CapMesh',
  capability_rejected: 'rejected in CapMesh',
  capability_unknown: 'unknown to CapMesh',
  capability_degraded: 'degraded in CapMesh',
  capability_not_approved: 'not approved in CapMesh',
  capmesh_unavailable: 'CapMesh registry unavailable (enforce fails closed)',
}

export function useReasonText(code) {
  return Object.hasOwn(USE_REASONS, code) ? USE_REASONS[code] : 'denied'
}

const MODE_LABEL = { observe: 'Observe', enforce: 'Enforce' }

// The mode dropdown's options: only what the server's (Rust's) fixed set lists, with its help text.
export function modeOptions(options) {
  const modes = options && Array.isArray(options.modes) ? options.modes : []
  const help = (options && options.mode_help) || {}
  return modes.filter(m => typeof m === 'string').map(m => ({ value: m, label: MODE_LABEL[m] || m, help: help[m] || '' }))
}

// Status as an icon + tooltip (compact top bar rule: no overlapping text).
const STATE = {
  granted: { status: 'allowed', icon: '✓', label: 'Granted to this application' },
  not_bound: { status: 'warning', icon: '!', label: 'Granted, but its catalog is not bound to this workspace: not usable here' },
  browse_only: { status: 'warning', icon: '!', label: 'Granted browse only: read is needed to use it' },
  available: { status: 'neutral', icon: '+', label: 'Available in this workspace, not granted' },
}

export function stateBadge(state) {
  return STATE[state] || STATE.available
}

// A skill is "seen" when the skills gate delivered it to an agent (rt.skills()); tools and servers when called.
function seenLabel(n, kind) {
  if (kind === 'skill') {
    if (!Number.isInteger(n) || n <= 0) return 'not delivered yet'
    return n === 1 ? 'delivered once' : `delivered ${n} times`
  }
  if (!Number.isInteger(n) || n <= 0) return 'not seen in use'
  return n === 1 ? 'seen once' : `seen ${n} times`
}

// One tab's rows: granted first (with seen-in-use), then available. `kind` is tool | mcp_server | skill.
export function tabRows(view, kind) {
  const k = view && view.kinds && view.kinds[kind]
  if (!k) return []
  const granted = (Array.isArray(k.granted) ? k.granted : []).filter(g => g && g.asset_id).map(g => ({
    key: g.asset_id, asset_id: g.asset_id, name: String(g.name || ''), kind, state: g.state || 'granted',
    seen: Number.isInteger(g.seen) ? g.seen : 0, seen_label: seenLabel(g.seen, kind), granted: true,
    badge: stateBadge(g.state || 'granted'), capmesh: provenanceBadge(g.capmesh),
  }))
  const available = (Array.isArray(k.available) ? k.available : []).filter(a => a && a.asset_id).map(a => ({
    key: a.asset_id, asset_id: a.asset_id, name: String(a.name || ''), kind, state: 'available', seen: 0,
    seen_label: '', granted: false, badge: stateBadge('available'), capmesh: provenanceBadge(a.capmesh),
  }))
  return [...granted, ...available]
}

// The Agents tab: each registered agent with its narrowing (the server's effective set).
export function agentRows(view) {
  const agents = (view && view.agents) || {}
  return Object.keys(agents).sort().map(id => {
    const a = agents[id] || {}
    const effective = Array.isArray(a.effective) ? a.effective : []
    return {
      key: id, agent: id, narrowed: a.narrowed === true, effective, keep: Array.isArray(a.keep) ? a.keep : null,
      deny_all: a.deny_all === true,
      summary: a.deny_all ? 'may use nothing' : a.narrowed ? `narrowed to ${effective.length}` : `the application's ${effective.length}`,
    }
  })
}

// What switching to `target` will do, with the preview count from recent would-deny records.
export function enforcePreview(view, target) {
  const n = view && view.enforce_preview && Number.isInteger(view.enforce_preview.would_deny_calls) ? view.enforce_preview.would_deny_calls : 0
  const days = (view && view.enforce_preview && view.enforce_preview.days) || 7
  if (target !== 'enforce') {
    return { count: n, text: 'Observe: calls proceed unchanged; each call outside the list writes a would-deny record (ids and codes, no content).' }
  }
  const deny = view && view.deny_all ? ' The list is empty: enforce withholds every tool, MCP server and skill call.' : ''
  return { count: n, text: `Enforce withholds calls outside the list. In the last ${days} days ${n === 1 ? '1 call' : `${n} calls`} would have been withheld.${deny}` }
}

// The grant ids (`kind:name`) an agent may keep: always a subset of the application's (an agent only narrows).
export function narrowChoices(view) {
  return Array.isArray(view && view.effective) ? view.effective.slice() : []
}

// "used by N applications" for the Tools / MCP gateway pages (`used_by` map from /resource-use).
export function usedByLabel(usedBy, assetId) {
  const n = usedBy && assetId && Number.isInteger(usedBy[assetId]) ? usedBy[assetId] : 0
  if (!n) return ''
  return n === 1 ? 'used by 1 application' : `used by ${n} applications`
}
