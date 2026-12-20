// The view of a client-side table: search, filters, a stable sort and one page, over at most 1,000 rows (the APIs
// cap their lists at that). Pure, so node --test covers what DataTable shows.

export const MAX_ROWS = 1000

function text(v) {
  return v === null || v === undefined || typeof v === 'object' ? '' : String(v).toLowerCase()
}

function missing(v) {
  return v === null || v === undefined || v === ''
}

function compare(a, b) {
  if (typeof a === 'number' && typeof b === 'number') return a - b
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: 'base' })
}

// rows: [{...}]; query: text searched (case-insensitive substring) in `fields` (every value when none given);
// filters: {key: value} (an empty value filters nothing); sort: {key, dir: 'asc' | 'desc'}; page: 1-based, clamped.
export function tableView(rows, { query = '', fields, filters, sort, page = 1, pageSize = 25 } = {}) {
  let out = (Array.isArray(rows) ? rows : []).slice(0, MAX_ROWS)
  const q = text(query).trim()
  if (q) {
    out = out.filter(r => {
      if (!r || typeof r !== 'object') return false
      const keys = Array.isArray(fields) && fields.length ? fields : Object.keys(r)
      return keys.some(k => text(r[k]).includes(q))
    })
  }
  for (const [key, want] of Object.entries(filters || {})) {
    if (missing(want)) continue
    out = out.filter(r => r && !missing(r[key]) && String(r[key]) === String(want))
  }
  if (sort && sort.key) {
    const sign = sort.dir === 'desc' ? -1 : 1
    // Array.prototype.sort is stable; the index tie-break keeps that explicit. Missing values sort last either way.
    out = out.map((r, i) => [r, i]).sort(([a, i], [b, j]) => {
      const va = a ? a[sort.key] : undefined
      const vb = b ? b[sort.key] : undefined
      if (missing(va) || missing(vb)) return missing(va) === missing(vb) ? i - j : (missing(va) ? 1 : -1)
      return sign * compare(va, vb) || i - j
    }).map(([r]) => r)
  }
  const size = Math.max(1, Math.floor(Number(pageSize)) || 25)
  const total = out.length
  const pages = Math.max(1, Math.ceil(total / size))
  const p = Math.min(pages, Math.max(1, Math.floor(Number(page)) || 1))
  return { rows: out.slice((p - 1) * size, p * size), total, pages, page: p }
}
