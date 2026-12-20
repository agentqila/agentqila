// Pure helpers for Account > Features. The server (Rust catalog + instance settings registry) decides everything:
// what a switch does, what locks it, whether it is live. This only groups rows and words the state.

/** Rows grouped by their group, in the order the server sent them. */
export function groupFeatures(rows) {
  const groups = []
  for (const r of rows || []) {
    let g = groups.find(x => x.name === r.group)
    if (!g) { g = { name: r.group, rows: [] }; groups.push(g) }
    g.rows.push(r)
  }
  return groups
}

/** { text, tone } for the state pill. A state the server does not know is "Managed on its page", never a guess. */
export function stateOf(row) {
  if (row.available === false) return { text: 'Not in this install', tone: 'plain' }
  if (row.state == null || row.state === '') return { text: 'Managed on its page', tone: 'plain' }
  if (row.state === 'on') return { text: 'On', tone: 'ok' }
  if (row.state === 'off') return { text: 'Off', tone: 'plain' }
  return { text: String(row.state), tone: 'info' }
}

/** "Last changed by X on DAY" or the honest alternative. */
export function changeLine(row) {
  if (row.changed_by && row.changed_at) return `Last changed by ${row.changed_by} on ${String(row.changed_at).slice(0, 10)}`
  if (row.editable) return row.source === 'env var' ? 'Set by an environment variable; never changed here' : 'Never changed here (default in use)'
  return 'Changes are recorded on its own page and in Audit'
}

/** How a change reaches the running process, in a short phrase ('' for a linked switch). */
export function appliesLine(row) {
  if (!row.editable) return ''
  if (row.pending_restart) return 'Saved; takes effect after a restart'
  return row.applies === 'restart' ? 'Takes effect after a restart' : 'Takes effect at once'
}

/** The sentence for what the current state means: the "on" sentence when on, the "off" one when off. */
export function effectLine(row) {
  if (row.state === 'on') return row.on
  if (row.state === 'off') return row.off
  return row.state ? `Currently ${row.state}.` : ''
}
