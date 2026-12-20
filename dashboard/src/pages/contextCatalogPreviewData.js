// MOCK-UP SAMPLE DATA. Everything here is invented for the /context-catalog-preview screens; nothing is read from, or
// written to, a server. It mirrors the shape the context catalog spec plans (Organization > Department > Namespace > Asset).

export const ORG = { id: 'org_acme', name: 'Acme Corp' }
export const KINDS = ['agent', 'tool', 'mcp_server', 'skill', 'dataset', 'prompt', 'policy']
export const KIND_LABEL = { agent: 'Agent', tool: 'Tool', mcp_server: 'MCP server', skill: 'Skill', dataset: 'Dataset', prompt: 'Prompt', policy: 'Policy' }
export const KIND_ICON = { agent: '◆', tool: '⚙', mcp_server: '⇄', skill: '✦', dataset: '▤', prompt: '❝', policy: '⚖' }
export const CLASSES = ['public', 'internal', 'confidential', 'restricted']
export const DATA_TAGS = ['pii', 'phi', 'pci']
export const APPROVALS = ['draft', 'approved', 'deprecated']
export const LEVELS = [
  { id: 'org', label: 'Organization' }, { id: 'department', label: 'Department' },
  { id: 'workspace', label: 'Workspace' }, { id: 'me', label: 'Me' },
]
// The viewer of the mock-up: Maya Ortiz, a Support engineer in workspace support-prod.
export const VIEWER = { id: 'maya', name: 'Maya Ortiz', department: 'support', workspace: 'support-prod' }
export const WORKSPACES = { 'support-prod': ['ns_tickets', 'ns_knowledge', 'ns_escalations', 'ns_billing'] }

export const DEPARTMENTS = [
  { id: 'support', name: 'Support', owner: 'Priya Nair', defaultClass: 'internal' },
  { id: 'finance', name: 'Finance', owner: 'Tom Becker', defaultClass: 'confidential' },
]
export const NAMESPACES = [
  { id: 'ns_tickets', name: 'tickets', department: 'support', owner: 'Maya Ortiz' },
  { id: 'ns_knowledge', name: 'knowledge', department: 'support', owner: 'Priya Nair' },
  { id: 'ns_escalations', name: 'escalations', department: 'support', owner: 'Priya Nair' },
  { id: 'ns_billing', name: 'billing', department: 'finance', owner: 'Tom Becker' },
  { id: 'ns_reporting', name: 'reporting', department: 'finance', owner: 'Lena Fischer' },
  { id: 'ns_treasury', name: 'treasury', department: 'finance', owner: 'Tom Becker' },
]

const a = (id, name, kind, ns, owner, cls, approval, version, description, extra = {}) =>
  ({ id, name, kind, ns, owner, class: cls, approval, version, description, tags: [], deps: [], grants: [], ...extra })

// class null = unclassified; owner null = unowned; hiddenFor = departments whose members cannot see the asset.
export const ASSETS = [
  a('support-triage', 'support-triage', 'agent', 'ns_tickets', 'Maya Ortiz', 'internal', 'approved', 'v14', 'Reads a new ticket, looks up the customer plan and billing state, and routes it.',
    { deps: ['triage-prompt', 'kb-search', 'zendesk-mcp', 'escalation-playbook', 'billing-lookup', 'pii-redaction', 'ticket-history'],
      grants: [{ who: 'support-agents', level: 'manage' }, { who: 'Lena Fischer', level: 'read' }], workspaces: ['support-prod', 'support-staging'] }),
  a('triage-prompt', 'triage-prompt', 'prompt', 'ns_tickets', 'Maya Ortiz', 'internal', 'approved', 'v9', 'System prompt for ticket triage.', { workspaces: ['support-prod'] }),
  a('ticket-history', 'ticket-history', 'dataset', 'ns_tickets', 'Priya Nair', 'confidential', 'approved', 'v3', 'Two years of closed tickets with customer names and emails.', { tags: ['pii'], workspaces: ['support-prod'] }),
  a('kb-search', 'kb-search', 'tool', 'ns_knowledge', 'Priya Nair', 'public', 'approved', 'v5', 'Searches the public help centre.', { deps: ['refund-faq'], workspaces: ['support-prod', 'support-staging'] }),
  a('refund-faq', 'refund-faq', 'dataset', 'ns_knowledge', null, 'public', 'draft', 'v1', 'Published refund answers.', { workspaces: ['support-prod'] }),
  a('escalation-playbook', 'escalation-playbook', 'skill', 'ns_escalations', 'Priya Nair', null, 'approved', 'v4', 'How and when to hand a case to a human.', { workspaces: ['support-prod'] }),
  a('zendesk-mcp', 'zendesk-mcp', 'mcp_server', 'ns_escalations', 'Priya Nair', 'confidential', 'approved', 'v2', 'MCP server in front of the Zendesk API.', { tags: ['pii'], workspaces: ['support-prod'] }),
  a('pii-redaction', 'pii-redaction', 'policy', 'ns_escalations', 'Maya Ortiz', 'internal', 'approved', 'v7', 'Masks emails and card numbers before a model call.', { workspaces: ['support-prod'] }),
  a('billing-lookup', 'billing-lookup', 'tool', 'ns_billing', 'Tom Becker', 'confidential', 'approved', 'v6', 'Looks up a customer plan and open invoices.',
    { deps: ['payments-ledger', 'bank-feed-mcp'], tags: ['pci'], workspaces: ['support-prod', 'finance-prod'] }),
  a('payments-ledger', 'payments-ledger', 'dataset', 'ns_billing', 'Tom Becker', 'restricted', 'approved', 'v12', 'Card payments with last four digits and settlement status.', { tags: ['pci', 'pii'], workspaces: ['finance-prod'] }),
  a('invoice-agent', 'invoice-agent', 'agent', 'ns_billing', 'Tom Becker', 'confidential', 'approved', 'v8', 'Drafts and sends monthly invoices.', { deps: ['billing-lookup'], workspaces: ['finance-prod'] }),
  a('quarterly-report-agent', 'quarterly-report-agent', 'agent', 'ns_reporting', 'Lena Fischer', 'internal', 'approved', 'v3', 'Builds the quarterly management report.', { deps: ['revenue-metrics', 'board-pack-prompt'], workspaces: ['finance-prod'] }),
  a('revenue-metrics', 'revenue-metrics', 'dataset', 'ns_reporting', 'Lena Fischer', 'confidential', 'approved', 'v21', 'Revenue by product and region.', { workspaces: ['finance-prod'] }),
  a('board-pack-prompt', 'board-pack-prompt', 'prompt', 'ns_reporting', 'Lena Fischer', null, 'draft', 'v2', 'Prompt for the board pack summary.', { workspaces: ['finance-prod'] }),
  a('treasury-sweep-agent', 'treasury-sweep-agent', 'agent', 'ns_treasury', 'Tom Becker', 'restricted', 'approved', 'v5', 'Moves idle cash between accounts.', { deps: ['bank-feed-mcp', 'wire-approval-policy'], hiddenFor: ['support'], workspaces: ['finance-prod'] }),
  a('bank-feed-mcp', 'bank-feed-mcp', 'mcp_server', 'ns_treasury', 'Tom Becker', 'restricted', 'approved', 'v3', 'MCP server over the bank statement feed.', { tags: ['pci'], hiddenFor: ['support'], workspaces: ['finance-prod'] }),
  a('wire-approval-policy', 'wire-approval-policy', 'policy', 'ns_treasury', null, 'restricted', 'approved', 'v2', 'Two-person approval for wires over a limit.', { hiddenFor: ['support'], workspaces: ['finance-prod'] }),
  a('legacy-faq-bot', 'legacy-faq-bot', 'agent', 'ns_knowledge', 'Priya Nair', 'public', 'deprecated', 'v1', 'Replaced by support-triage.', { workspaces: [] }),
]

// Grants that flow down from a node (inheritance), shown on every asset page under it.
export const NODE_GRANTS = {
  support: [{ who: 'all-staff', level: 'browse' }, { who: 'support-agents', level: 'read' }],
  finance: [{ who: 'finance-team', level: 'read' }, { who: 'auditors', level: 'browse' }],
  ns_tickets: [{ who: 'support-agents', level: 'content' }],
  ns_billing: [{ who: 'support-agents', level: 'browse' }],
  ns_treasury: [{ who: 'treasury-ops', level: 'manage' }],
}

export const RUNS = [
  { id: 'run_8f21', asset: 'support-triage', when: '12 min ago', outcome: 'ok', uses: ['triage-prompt', 'kb-search', 'billing-lookup'] },
  { id: 'run_8f1c', asset: 'support-triage', when: '41 min ago', outcome: 'ok', uses: ['triage-prompt', 'zendesk-mcp', 'escalation-playbook'] },
  { id: 'run_8e90', asset: 'support-triage', when: '2 h ago', outcome: 'blocked by pii-redaction', uses: ['triage-prompt', 'pii-redaction'] },
  { id: 'run_8e12', asset: 'support-triage', when: 'yesterday', outcome: 'ok', uses: ['kb-search', 'ticket-history'] },
  { id: 'run_7d03', asset: 'invoice-agent', when: '3 h ago', outcome: 'ok', uses: ['billing-lookup'] },
  { id: 'run_7c55', asset: 'treasury-sweep-agent', when: 'yesterday', outcome: 'ok', uses: ['bank-feed-mcp', 'wire-approval-policy'] },
]

export const AUDIT = [
  { asset: 'support-triage', when: 'Today 09:12', actor: 'Maya Ortiz', action: 'Approved version v14', reason: 'Passed evaluation gate' },
  { asset: 'support-triage', when: 'Yesterday 16:40', actor: 'Priya Nair', action: 'Granted read to Lena Fischer', reason: 'Finance review of billing answers' },
  { asset: 'support-triage', when: 'Mon 11:05', actor: 'catalog-sync', action: 'Classification raised internal to restricted (derived)', reason: 'Depends on payments-ledger (restricted) through billing-lookup' },
  { asset: 'support-triage', when: 'Last week', actor: 'Maya Ortiz', action: 'Bound to workspace support-staging', reason: 'Staging soak test' },
  { asset: 'payments-ledger', when: 'Today 08:30', actor: 'Tom Becker', action: 'Tagged pci, pii', reason: 'Quarterly data review' },
]

export const FRAMEWORKS = [
  { id: 'gdpr', label: 'GDPR', measures: ['classified', 'pii'] },
  { id: 'hipaa', label: 'HIPAA', measures: ['phi', 'restricted'] },
  { id: 'soc2', label: 'SOC 2', measures: ['owned', 'lineage'] },
]

const byId = Object.fromEntries(ASSETS.map(x => [x.id, x]))
export const assetById = (id) => byId[id] || null
export const nsById = (id) => NAMESPACES.find(n => n.id === id) || null
export const departmentOf = (asset) => (nsById(asset.ns) || {}).department
const rank = (c) => (c ? CLASSES.indexOf(c) : -1)

// The strictest class among the asset itself and everything it depends on (transitively). Returns the class and the dependency
// that raised it (null when the asset's own class is the strictest).
export function effectiveClass(asset, seen = new Set()) {
  let best = { cls: asset.class, via: null }
  if (seen.has(asset.id)) return best
  seen.add(asset.id)
  for (const d of asset.deps) {
    const dep = byId[d]
    if (!dep) continue
    const inner = effectiveClass(dep, seen)
    if (rank(inner.cls) > rank(best.cls)) best = { cls: inner.cls, via: inner.via || dep }
  }
  return best
}

export function usedBy(id) { return ASSETS.filter(x => x.deps.includes(id)) }
export function runsOf(id) { return RUNS.filter(r => r.asset === id || r.uses.includes(id)) }

// Grants of an asset: from its department, its namespace, and directly on it, each labelled with where it comes from.
export function grantsOf(asset) {
  const dep = departmentOf(asset)
  const ns = nsById(asset.ns)
  const d = DEPARTMENTS.find(x => x.id === dep)
  return [
    ...(NODE_GRANTS[dep] || []).map(g => ({ ...g, from: `Department ${d.name}`, inherited: true })),
    ...(NODE_GRANTS[asset.ns] || []).map(g => ({ ...g, from: `Namespace ${ns.name}`, inherited: true })),
    ...asset.grants.map(g => ({ ...g, from: 'Direct on this asset', inherited: false })),
  ]
}

// Does the viewer at this level see the asset? 'org' sees everything; the other levels never show an asset hidden from the
// viewer's department. department: the viewer's department; workspace: assets bound to the viewer's workspace; me: owned or granted directly.
export function visibleAt(asset, level, viewer = VIEWER) {
  if (level === 'org') return true
  if ((asset.hiddenFor || []).includes(viewer.department)) return false
  if (level === 'department') return departmentOf(asset) === viewer.department
  if (level === 'workspace') return (asset.workspaces || []).includes(viewer.workspace)
  if (level === 'me') return asset.owner === viewer.name || asset.grants.some(g => g.who === viewer.name || g.who === viewer.id)
  return false
}
export function filterByLevel(assets, level, viewer = VIEWER) { return assets.filter(x => visibleAt(x, level, viewer)) }

export function searchAssets(assets, q) {
  const s = String(q || '').trim().toLowerCase()
  if (!s) return assets
  return assets.filter(x => [x.name, x.kind, KIND_LABEL[x.kind], x.owner || 'unowned', x.class || 'unclassified', x.description, x.approval, ...x.tags].join(' ').toLowerCase().includes(s))
}

// Tree of the (already filtered) assets: departments > namespaces > assets, with counts; empty branches are dropped.
export function buildTree(assets) {
  return DEPARTMENTS.map(d => {
    const namespaces = NAMESPACES.filter(n => n.department === d.id).map(n => {
      const items = assets.filter(x => x.ns === n.id)
      return { ...n, assets: items, count: items.length }
    }).filter(n => n.count)
    return { ...d, namespaces, count: namespaces.reduce((s, n) => s + n.count, 0) }
  }).filter(d => d.count)
}

// Classification and compliance figures over a set of assets.
export function classificationStats(assets) {
  const total = assets.length || 1
  const byClass = Object.fromEntries(CLASSES.map(c => [c, assets.filter(x => x.class === c).length]))
  const unclassified = assets.filter(x => !x.class).length
  const unowned = assets.filter(x => !x.owner).length
  const agents = assets.filter(x => x.kind === 'agent')
  const agentsOnRestricted = agents.filter(x => effectiveClass(x).cls === 'restricted')
  const withLineage = assets.filter(x => x.deps.length || usedBy(x.id).length)
  const pct = (n) => Math.round((n / total) * 100)
  return {
    total: assets.length, byClass, unclassified, unowned, agentsOnRestricted,
    classifiedPct: pct(assets.length - unclassified), ownedPct: pct(assets.length - unowned), lineagePct: pct(withLineage.length),
    tagged: Object.fromEntries(DATA_TAGS.map(t => [t, assets.filter(x => x.tags.includes(t)).length])),
  }
}
