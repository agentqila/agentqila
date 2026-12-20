// "As of" marker for answers read from the hourly rollup (the server adds `as_of`, an ISO time, and `rollup.through`):
// the closed hours come from a rollup, the open hours are read live, so the page is current to `as_of`.

/** Text for the marker, or '' when the answer carries no `as_of` (it was read straight from the raw rows). */
export function asOfText(data) {
  const iso = data && typeof data.as_of === 'string' ? data.as_of : ''
  const t = Date.parse(iso)
  if (!iso || Number.isNaN(t)) return ''
  const d = new Date(t)
  const hh = String(d.getUTCHours()).padStart(2, '0')
  const mm = String(d.getUTCMinutes()).padStart(2, '0')
  const ss = String(d.getUTCSeconds()).padStart(2, '0')
  return `as of ${hh}:${mm}:${ss} UTC`
}

/** True when percentiles in this answer are approximate (read from histograms). */
export function isApproximate(timing) {
  return !!(timing && timing.approximate === true)
}
