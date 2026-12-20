// Safety > Operations: the view model of GET /api/proxy-ops (dashboard/proxy_ops.py). Pure (node --test).
// Honest labels: an unknown figure is an em dash, never 0 or 0 %; an estimated figure says "est."; a blocked request
// is policy working and never added to the failures; the provider, stream, policy, delivery, usage and recording
// answers stay separate (no blended success number).

export const DASH = '—'
export const RANGES = ['24h', '7d', '30d']

const isNum = (v) => typeof v === 'number' && Number.isFinite(v)

/** "98.5%", or an em dash when the rate is unknown (null: nothing to divide by). */
export const pct = (v) => (isNum(v) ? `${v}%` : DASH)
/** An integer with thousands separators, or an em dash when unknown. */
export const num = (v) => (isNum(v) ? v.toLocaleString('en-US') : DASH)
/** Milliseconds, or an em dash. */
export const ms = (v) => (isNum(v) ? `${v.toLocaleString('en-US', { maximumFractionDigits: 1 })} ms` : DASH)
/** Seconds as "42 s" / "3 min", or an em dash. */
export const secs = (v) => (!isNum(v) ? DASH : v < 120 ? `${Math.round(v)} s` : `${Math.round(v / 60)} min`)

const row = (label, value, extra = {}) => ({ label, value, ...extra })

/** The range id the server accepts, else the default. */
export const rangeOf = (r) => (RANGES.includes(r) ? r : '24h')

/** The read URL: ?range=..&clients=a,b (clients already comma-joined by clientsParam). */
export function opsQuery(range, clientsQ) {
  const q = new URLSearchParams({ range: rangeOf(range) }).toString()
  return '/api/proxy-ops?' + q + (clientsQ ? '&clients=' + clientsQ.split(',').map(encodeURIComponent).join(',') : '')
}

/** The cards of a response. Each: {id, title, question, basis, headline: {label, value}, rows, note, tone}. */
export function opsModel(d) {
  if (!d || typeof d !== 'object' || !d.provider || !d.stream) return null
  const p = d.provider, s = d.stream, pol = d.policy || {}, del = d.delivery || {}, u = d.usage || {}
  const cards = []
  cards.push({
    id: 'provider', title: 'Provider', question: 'Did the provider answer?', basis: p.basis, tone: 'neutral',
    headline: { label: 'answered below HTTP 400', value: pct(p.ok_pct) },
    rows: [row('Requests forwarded', num(p.requests)), row('Rate limited (429)', `${num(p.rate_limited)} · ${pct(p.rate_limited_pct)}`),
      row('Server errors (5xx)', `${num(p.server_errors)} · ${pct(p.server_error_pct)}`),
      row('Could not be reached', num(p.unreachable)),
      row('First byte p50 / p95', `${ms(p.upstream_ttfb_p50_ms)} / ${ms(p.upstream_ttfb_p95_ms)}`),
      row('Whole reply p50 / p95', `${ms(p.reply_latency_p50_ms)} / ${ms(p.reply_latency_p95_ms)}`)],
    note: 'A stream the provider answered with 200 can still end early: see Stream completion.',
  })
  cards.push({
    id: 'stream', title: 'Stream completion', question: 'Did streamed replies reach their end?', basis: s.basis, tone: 'neutral',
    headline: { label: 'streams complete', value: pct(s.success_rate_pct) },
    rows: [row('Streamed calls', num(s.streamed)), row('Complete', num(s.complete)), row('Incomplete', num(s.incomplete)),
      row('Failed (provider error)', num(s.failed)),
      row('Not counted: blocked, client gone', `${num(s.blocked)}, ${num(s.client_gone)}`),
      row('Completion unknown (older rows)', num(s.unknown))],
    detail: (s.by_termination || []).map((t) => row(`${t.completion} · ${t.termination || DASH}`, num(t.calls))),
    note: 'Rate = complete / (complete + incomplete + failed). Unknown rows are in neither side.',
  })
  cards.push({
    id: 'policy', title: 'Policy', question: 'What did the proxy’s own rules stop?', basis: pol.basis, tone: 'enforcement',
    headline: { label: 'requests blocked by a rule', value: num(pol.blocked_requests) },
    rows: [row('Streams ended by policy', num(pol.blocked_streams))],
    note: 'A block is the policy working. It is not counted as a failure anywhere on this tab.',
  })
  cards.push({
    id: 'delivery', title: 'Client delivery', question: 'Did the client stay for the reply?', basis: del.basis, tone: 'neutral',
    headline: { label: 'streams the client dropped', value: num(del.client_gone) },
    rows: [row('Share of streams', pct(del.client_gone_pct))],
    note: 'Streams only: a dropped non-stream call is not recorded.',
  })
  const est = isNum(u.estimated) && u.estimated > 0
  cards.push({
    id: 'usage', title: 'Usage confidence', question: 'How far can the token numbers be trusted?', basis: u.basis, tone: est ? 'estimate' : 'neutral',
    headline: { label: 'calls with measured usage', value: pct(u.measured_pct) },
    rows: [row('Measured', num(u.measured)), row('Partial (stream ended early)', num(u.partial)),
      row('Estimated', num(u.estimated), { est }), row('Missing', num(u.missing)), row('Basis unknown (older rows)', num(u.unknown))],
    note: est ? 'est.: the proxy’s own estimate, not the provider’s usage.' : '',
  })
  const r = d.recording
  cards.push({
    id: 'recording', title: 'Recording', question: 'Is every record being kept?', basis: 'the proxy’s /__cc_status', tone: 'neutral',
    headline: { label: 'records waiting in the outbox', value: r ? num(r.outbox_backlog) : DASH },
    rows: r ? [row('Oldest waiting', secs(r.backlog_age_s)), row('Quarantined (mandatory)', num(r.mandatory_quarantined)),
      row('Optional records dropped', num(r.optional_dropped)), row('Outbox', r.outbox === true ? 'on' : r.outbox === false ? 'off' : DASH)]
      : [],
    note: r ? '' : 'Not available: the proxy did not answer, or this view is limited to a workspace (the outbox is not per workspace).',
  })
  const rep = d.replicas
  cards.push({
    id: 'replicas', title: 'Replicas', question: 'Are the proxy replicas alive?', basis: 'the replica registry', tone: 'neutral',
    headline: { label: 'replicas live', value: rep ? `${num(rep.live)} of ${num(rep.registered)}` : DASH },
    rows: rep ? [row('Live but not ready', num(rep.not_ready)), row('Key mismatch', num(rep.key_mismatch)),
      row('Oldest heartbeat', secs(rep.oldest_heartbeat_age_s))] : [],
    note: rep ? '' : 'Not available: no replica registry (local mode) or this view is limited to a workspace.',
  })
  return cards
}

/** The line under the title for a selection. */
export const scopeLine = (d, clientsQ) => (d && d.totals ? `${num(d.totals.calls)} recorded calls${clientsQ ? ' from the selected clients' : ''} in this range` : '')

/** Per-client rows; they add up to the total. */
export const clientRows = (d) => (d && Array.isArray(d.by_client) ? d.by_client : [])
export const clientSum = (d) => clientRows(d).reduce((a, c) => a + c.calls, 0)
