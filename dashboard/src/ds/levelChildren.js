// The child table of a department or org roll-up (view levels D5): rows and their total, from the `children` the server
// sends next to the totals. Pure (node --test). The total is the sum of the rows, so the table can be checked against the
// figures above it; an answer with no `children` (one workspace, or an older server) gives no rows.
const n = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0)

export function childRows(data) {
  const kids = data && Array.isArray(data.children) ? data.children : []
  const rows = kids.filter(k => k && typeof k.workspace === 'string')
    .map(k => ({ workspace: k.workspace, name: String(k.name || k.workspace), runs: n(k.runs), requests: n(k.requests), cost: n(k.cost) }))
  const total = rows.reduce((t, r) => ({ runs: t.runs + r.runs, requests: t.requests + r.requests, cost: t.cost + r.cost }),
    { runs: 0, requests: 0, cost: 0 })
  return { rows, total }
}

export const fmtChildCost = (usd) => `$${n(usd).toFixed(n(usd) < 1 ? 4 : 2)}`

/** True when the per-workspace rows add up to the headline runs and requests (the page can say "adds up"; if not it must not). */
export function addsUp(data) {
  const { rows, total } = childRows(data)
  if (!rows.length) return false
  const runs = data && data.runs ? n(data.runs.count) : null
  const reqs = data && data.spend ? n(data.spend.requests) : null
  return (runs === null || runs === total.runs) && (reqs === null || reqs === total.requests)
}
