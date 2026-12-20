// Rows for the Telemetry export page from GET /api/config/telemetry-catalog (groups by export class, levels) and
// GET /api/config/otel. Nothing is invented: a count of fields per level is a count of the real catalogue.
const arr = (x) => (Array.isArray(x) ? x : [])

export const TREATMENT = {
  public: 'Sent as is',
  pseudonymized: 'Replaced by a one-way hash',
  local_only: 'Never sent (local only)',
}
export const treatment = (cls) => TREATMENT[cls] || String(cls || 'unknown')

/** One row per catalogue field: name, signal, level, class, treatment, and whether it can ever be sent. */
export function fieldRows(cat) {
  const groups = (cat && cat.groups) || {}
  const out = []
  for (const [cls, fields] of Object.entries(groups)) {
    for (const f of arr(fields)) out.push({ name: f.name, signal: f.signal, level: f.level, cls, treat: treatment(cls), canSend: cls !== 'local_only', description: f.description || '' })
  }
  const order = { public: 0, pseudonymized: 1, local_only: 2 }
  return out.sort((a, b) => (order[a.cls] ?? 9) - (order[b.cls] ?? 9) || String(a.name).localeCompare(String(b.name)))
}

/** The levels (from the catalogue, else error/warn/info/debug) with how many sendable fields each adds, and the current one. */
export function levelRows(cat, current) {
  const levels = arr(cat && cat.levels).length ? cat.levels.map(String) : ['error', 'warn', 'info', 'debug']
  const rows = fieldRows(cat).filter((f) => f.canSend)
  return levels.map((name) => ({ name, fields: rows.filter((f) => f.level === name).length, current: name === current }))
}

/** Signals with their exported / failed counts from the proxy report (null when it does not report). */
export function signalRows(m) {
  return arr(m && m.signals).map((s) => ({ name: s.name, exported: s.exported, failed: s.failed }))
}
