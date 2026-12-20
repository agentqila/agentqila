// The sample organization ("Acme Corp (sample)"): pure helpers for the card, the banner and the row badges. Rust decides what the sample is and
// whether it may be loaded (cc-policy::sample_org, through GET /api/account/sample-org); this file only turns the answer into words and states.

export const SAMPLE_BADGE = 'Sample'
const arr = (x) => (Array.isArray(x) ? x : [])

/** What loading creates, as short list items (counts from the server's `creates`). */
export function createsList(creates) {
  const c = creates || {}
  const n = (v, one, many) => `${v} ${v === 1 ? one : many}`
  return [
    `A made-up company, Acme Corp (sample), with ${n(c.departments ?? 3, 'department', 'departments')}: Engineering, Finance and Customer Support`,
    `${n(c.workspaces ?? 4, 'workspace', 'workspaces')} in them, such as Engineering Platform and Finance Reporting`,
    `${n(c.people ?? 6, 'person', 'people')} who cannot sign in, so View as has roles to try`,
    `${n(c.runs ?? 20, 'run', 'runs')} with costs and guard warnings, and a monthly budget per workspace`,
  ]
}

/** The card's state from the status read: loading, error, present, blocked (the install refuses, with the reason and whether force can override), or absent (can load). */
export function cardState(s) {
  if (!s || s.loading) return { kind: 'loading' }
  if (s.error) return { kind: 'error', words: s.error }
  const d = s.data || {}
  if (d.present) return { kind: 'present' }
  const p = d.plan || {}
  if (p.action === 'refuse') return { kind: 'blocked', words: p.reason || 'This install cannot take the sample right now.', forceable: !!p.forceable, code: p.code }
  return { kind: 'absent', note: p.note || '', blend: !!p.blend }
}

/** The words of a failed load or removal: the server's reason when it gives one. */
export function failureWords(e) {
  const b = e && e.body
  if (b && typeof b.reason === 'string' && b.reason) return b.reason
  return (e && e.message) || 'The change was not made. Nothing was changed.'
}

/** Whether a failed load can be retried with force (the server says so; a name clash never can). */
export function forceable(e) {
  return !!(e && e.body && e.body.forceable === true)
}

/** The one line shown on pages while the sample is present. */
export const BANNER_TEXT = 'Showing sample data (Acme Corp, made up).'

/** The set of ids the sample owns, per kind, for a row badge. */
export function sampleIds(data) {
  const ids = (data && data.ids) || {}
  return { departments: new Set(arr(ids.departments)), workspaces: new Set(arr(ids.workspaces)), principals: new Set(arr(ids.principals)) }
}

/** Whether a page that has only the placeholders (default department / default workspace) should offer the sample, and the sample is not loaded. */
export function offerSample(status, onlyPlaceholders) {
  return !!onlyPlaceholders && !!status && !status.loading && !status.error && !!status.data && !status.data.present
}

/** The confirm texts. */
export const CONFIRM = {
  load: { title: 'Load the sample organization', confirm: 'Load sample data',
    body: 'This adds a made-up company with departments, workspaces, people, runs and budgets, all labelled Sample. Your own data is not changed or mixed in. You can remove the sample any time.' },
  remove: { title: 'Remove the sample organization', confirm: 'Remove sample data',
    body: 'This deletes exactly the sample departments, workspaces, people, runs and budgets, and nothing else. Your own data stays.' },
}
