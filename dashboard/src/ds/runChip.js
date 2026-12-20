// The run chip of a detection or an incident: which run it was tagged with by the detector (the server's `run_id`; the Rust core picks it).
// Pure (node --test). A detection about an aggregate with no run has no id: there is no chip (an empty state, never an error).
const SAFE = /^[0-9A-Za-z._:-]{1,80}$/

/** {id, short, to, label} for a run id, or null when there is none (or it is not a plain id, so it never reaches a URL). */
export function runChipModel(runId) {
  const id = typeof runId === 'string' ? runId.trim() : ''
  if (!id || !SAFE.test(id)) return null
  return { id, short: id.slice(0, 8), to: `/runs/${encodeURIComponent(id)}`, label: `Open run ${id}` }
}
