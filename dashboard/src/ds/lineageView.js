// Pure helpers for the Lineage page. Input rows are the nodes of /api/lineage (global, 24 h) or /api/runs/{id}/lineage (one run):
// {source: 'type/name', input_tokens, output_tokens, transformations: ['compressed','pii_detected','redacted','blocked'], timestamp,
//  and, for a run: pii_count, secrets_count, blocked_count, redacted, pii_types, rows}.
// Handling is derived from what is recorded (blocked, redacted, passed). Tokenized/restored and data classes other than the
// PII and secret evidence are not recorded, so they are never produced here.

export const HANDLING = {
  passed: { id: 'passed', word: 'Passed unchanged', color: '#3B82F6', width: 2, dash: '' },
  redacted: { id: 'redacted', word: 'Redacted (removed)', color: '#A78BFA', width: 2.5, dash: '7 4' },
  tokenized: { id: 'tokenized', word: 'Tokenized (restorable)', color: '#22D3EE', width: 2.5, dash: '2 4', captured: false },
  blocked: { id: 'blocked', word: 'Blocked', color: '#EF4444', width: 4, dash: '' },
}
export const HANDLING_LIST = ['passed', 'redacted', 'tokenized', 'blocked'].map(k => HANDLING[k])
const RANK = { passed: 0, redacted: 1, blocked: 2 }

const num = v => (Number.isFinite(Number(v)) ? Number(v) : 0)

export const sourceKind = source => String(source || '').split('/')[0] || 'other'
const KIND_LABELS = { user: 'User prompt', tool: 'Tool results', mcp: 'MCP servers', retrieval: 'Retrieved docs', rag: 'Retrieved docs', web: 'Web content',
  handoff: 'Handoffs', agent: 'Agent handoffs', a2a: 'Agent to agent', memory_read: 'Memory reads', llm_call: 'Model calls', system: 'System prompt', history: 'History' }
export const kindLabel = kind => KIND_LABELS[kind] || kind

export function nodeHandling(n) {
  const t = Array.isArray(n && n.transformations) ? n.transformations : []
  if (t.includes('blocked') || num(n && n.blocked_count) > 0) return 'blocked'
  if (t.includes('redacted') || (n && n.redacted)) return 'redacted'
  return 'passed'
}

/** Classes with evidence in the row: personal-data (PII found), secret (secret found). [] = nothing known, the UI says 'not classified'. */
export function nodeClasses(n) {
  const t = Array.isArray(n && n.transformations) ? n.transformations : []
  const out = []
  if (num(n && n.pii_count) > 0 || t.includes('pii_detected')) out.push('personal-data')
  if (num(n && n.secrets_count) > 0) out.push('secret')
  return out
}

export const savingsPct = n => (num(n.input_tokens) > 0 ? Math.round((1 - num(n.output_tokens) / num(n.input_tokens)) * 1000) / 10 : 0)

/** A source that matters: something was blocked or redacted, or the detectors found personal data or a secret in it. */
export const isImportant = n => !!n && (num(n.blocked_count) > 0 || !!n.redacted || nodeClasses(n).length > 0
  || (Array.isArray(n.transformations) && (n.transformations.includes('blocked') || n.transformations.includes('redacted'))))
export const importantNodes = nodes => (Array.isArray(nodes) ? nodes : []).filter(isImportant)

export function filterNodes(nodes, kind) {
  const list = Array.isArray(nodes) ? nodes : []
  return kind ? list.filter(n => sourceKind(n.source) === kind) : list
}
export const kindsOf = nodes => [...new Set((Array.isArray(nodes) ? nodes : []).map(n => sourceKind(n.source)).filter(Boolean))]

/**
 * Sources of the flow graph: rows grouped by source type, biggest first, at most `max` groups (the rest joined as 'Other sources').
 * -> {sources: [{id, kind, label, rows, tokensIn, tokensOut, handling, blockedRows, classes, members}], windowTokens, totalIn, hiddenKinds}
 */
export function flowModel(nodes, max = 8) {
  const groups = new Map()
  for (const n of Array.isArray(nodes) ? nodes : []) {
    const kind = sourceKind(n.source)
    const g = groups.get(kind) || { id: `k:${kind}`, kind, label: kindLabel(kind), rows: 0, tokensIn: 0, tokensOut: 0, handling: 'passed', blockedRows: 0, classes: new Set(), members: [] }
    g.rows += Math.max(1, num(n.rows)); g.tokensIn += num(n.input_tokens); g.tokensOut += num(n.output_tokens)
    const h = nodeHandling(n)
    if (RANK[h] > RANK[g.handling]) g.handling = h
    if (h === 'blocked') g.blockedRows += Math.max(1, num(n.blocked_count))
    for (const c of nodeClasses(n)) g.classes.add(c)
    g.members.push(n.source)
    groups.set(kind, g)
  }
  let list = [...groups.values()].sort((a, b) => b.tokensIn - a.tokensIn || a.kind.localeCompare(b.kind))
  let hiddenKinds = 0
  if (list.length > max) {
    const rest = list.slice(max - 1)
    const o = { id: 'k:other', kind: 'other', label: 'Other sources', rows: 0, tokensIn: 0, tokensOut: 0, handling: 'passed', blockedRows: 0, classes: new Set(), members: [] }
    for (const g of rest) {
      o.rows += g.rows; o.tokensIn += g.tokensIn; o.tokensOut += g.tokensOut; o.blockedRows += g.blockedRows
      if (RANK[g.handling] > RANK[o.handling]) o.handling = g.handling
      g.classes.forEach(c => o.classes.add(c)); o.members.push(...g.members)
    }
    hiddenKinds = rest.length
    list = [...list.slice(0, max - 1), o]
  }
  const sources = list.map(g => ({ ...g, classes: [...g.classes].sort() }))
  return { sources, windowTokens: sources.reduce((t, s) => t + s.tokensOut, 0), totalIn: sources.reduce((t, s) => t + s.tokensIn, 0), hiddenKinds }
}

/** 'personal-data, secret . passed' or 'class not captured . blocked': the label of a flow edge. */
export function edgeText(source) {
  return `${source.classes.length ? source.classes.join(', ') : 'class not captured'} · ${source.handling}`
}

/** The four KPI tiles (same figures as the old page) with their sub lines. */
export function kpiTiles(summary, nodes) {
  const s = summary || {}
  const orig = num(s.total_original_tokens); const cur = num(s.total_current_tokens)
  return [
    { id: 'nodes', label: 'Total nodes', value: num(s.total_nodes).toLocaleString(), sub: `${kindsOf(nodes).length} source kind(s)` },
    { id: 'original', label: 'Original tokens', value: orig.toLocaleString(), sub: 'before AgentQila' },
    { id: 'current', label: 'Current tokens', value: cur.toLocaleString(), sub: 'what the model received' },
    { id: 'savings', label: 'Savings', value: `${num(s.savings_pct)}%`, sub: `${(orig - cur).toLocaleString()} tokens saved` },
  ]
}

/** 'showing 200 of 134,124' when the API cut the node list (data.truncated), else ''. */
export function truncationNote(shown, data) {
  if (!data || !data.truncated) return ''
  return `showing ${num(shown).toLocaleString('en-US')} of ${num(data.total).toLocaleString('en-US')} packets`
}

/** The Sources collapsible's summary: 'N of M row(s)' plus the truncation note. The tile figures above it cover the whole window. */
export function listSummary(filtered, shown, data) {
  const cut = truncationNote(shown, data)
  return `${filtered} of ${shown} row(s)${cut ? ` · ${cut} (newest listed; the totals above cover all)` : ''}`
}
