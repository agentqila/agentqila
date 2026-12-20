// Cap for long lists: show the first `shown` rows (default 100); 'show more' adds a step.
export const LIST_CAP = 100
export function capRows(rows, shown = LIST_CAP) {
  const r = Array.isArray(rows) ? rows : []
  return { rows: r.slice(0, shown), hidden: Math.max(0, r.length - shown) }
}
export const nextShown = (shown, step = LIST_CAP) => shown + step

/** Cap grouped requests ([{turn, agents:[{requests}]}]) at `limit` requests in display order; -> {groups, hidden}. */
export function capGroups(groups, limit = LIST_CAP) {
  let left = limit
  let total = 0
  const out = []
  for (const g of Array.isArray(groups) ? groups : []) {
    const agents = []
    for (const a of g.agents || []) {
      const reqs = a.requests || []
      total += reqs.length
      if (left > 0) { const take = reqs.slice(0, left); left -= take.length; agents.push({ ...a, requests: take }) }
    }
    if (agents.length) out.push({ ...g, agents })
  }
  return { groups: out, hidden: total - (limit - left) }
}
