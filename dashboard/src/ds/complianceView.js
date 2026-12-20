// Models for the Compliance page additions: coverage, retention and the audit CSV. Only recorded facts are used; owners,
// tags, retention periods and approvals are not recorded (see captureRegister) and are never guessed.
const arr = (x) => (Array.isArray(x) ? x : [])
const fin = (x) => typeof x === 'number' && Number.isFinite(x)

/** Coverage of namespaces. nodes: GET /api/catalog/tree nodes; summaries: {nodeId: summary} (budget_usd); grants: the
 * admin grant list or null when it could not be read. Returns the tiles that can be computed. */
export function coverageModel({ nodes, summaries, grants } = {}) {
  const ns = arr(nodes).filter((n) => n && n.kind === 'namespace')
  const total = ns.length
  const known = ns.filter((n) => summaries && summaries[n.id])
  const withBudget = known.filter((n) => fin(summaries[n.id].budget_usd) && summaries[n.id].budget_usd > 0).length
  let withGrants = null
  if (Array.isArray(grants)) {
    const scopes = new Set(grants.map((g) => g.scope))
    const orgWide = [...scopes].some((sc) => /^org/.test(String(sc)))
    withGrants = ns.filter((n) => orgWide || scopes.has(n.id) || scopes.has(n.parent)).length
  }
  return {
    total,
    budget: total ? { n: withBudget, of: known.length, missing: known.filter((n) => !(fin(summaries[n.id].budget_usd) && summaries[n.id].budget_usd > 0)).map((n) => n.name || n.id) } : null,
    grants: withGrants === null || !total ? null : { n: withGrants, of: total },
  }
}

/** Stored rows from GET /api/content-storage, which counts in the background: 'Counting…' until the first count is done
 * (or '~N' when the server gave its estimate), 'Unavailable' when the count failed. */
function storedRows(st) {
  if (!st || !fin(st.rows)) return 'Unknown'
  const n = st.rows.toLocaleString('en-US')
  if (st.counts_state === 'computing' || st.counts_state === 'unavailable') {
    if (st.approximate === true) return `~${n} (counting…)`
    return st.counts_state === 'computing' ? 'Counting…' : 'Unavailable'
  }
  return n
}

/** Retention rows from GET /api/content-storage (recording, rows, by_protection) and the privacy model. */
export function retentionRows(st, privacy) {
  const rec = st && st.recording && typeof st.recording === 'object' ? st.recording : null
  return [
    { k: 'Content storage', v: rec ? (rec.store_content ? 'On' : 'Off (nothing kept)') : 'Unknown', tag: privacy && privacy.mode ? `Mode: ${privacy.mode}` : '' },
    { k: 'Stored rows', v: storedRows(st), tag: st && st.counts_at && ['fresh', 'stale'].includes(st.counts_state) ? `as of ${new Date(st.counts_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}` : '' },
    { k: 'Protection of stored text', v: rec && rec.store_content ? (rec.content_protection || 'redacted') : 'not applicable', tag: '' },
    { k: 'Vault key', v: privacy && privacy.keySet === true ? 'Set' : privacy && privacy.keySet === false ? 'Not set' : 'Unknown', tag: '' },
  ]
}

const csvCell = (v) => {
  const s = String(v == null ? '' : v)
  const safe = /^[=+\-@]/.test(s) ? `'${s}` : s  // a spreadsheet must not run a cell as a formula
  return /[",\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe
}

/** CSV of audit rows (metadata only: when, who, what, resource, decision code, detail). */
export function auditCsv(rows, decisionOf) {
  const head = ['when', 'who', 'what', 'resource', 'decision', 'reason']
  const lines = arr(rows).map((a) => {
    const d = decisionOf ? decisionOf(a) : null
    return [a.timestamp, a.actor, a.action, a.resource_id, d ? d.label : '', a.detail].map(csvCell).join(',')
  })
  return [head.join(','), ...lines].join('\n')
}
