// View model of the Reliability page, from /api/reliability. Requests ok % = forwarded requests the provider answered
// below HTTP 400, over all forwarded requests (stated on the page). Retries and timeouts are not recorded by the proxy:
// they say so. There is no SLO target in the product, so no error-budget burn is shown.
const fin = (x) => typeof x === 'number' && Number.isFinite(x)

export const OK_DEFINITION = 'Requests ok % = forwarded requests the provider answered with HTTP below 400, out of all forwarded requests. Unreachable provider counts as failed.'

export function reliabilityModel(r) {
  if (!r || typeof r !== 'object') return null
  const total = r.requests || 0
  const failed = r.failed || 0
  const t = r.timing
  return {
    empty: total === 0,
    okPct: fin(r.ok_pct) ? r.ok_pct : null,
    errorPct: fin(r.error_pct) ? r.error_pct : null,
    requests: total, failed,
    rateLimited: r.rate_limited || 0, serverErrors: r.server_errors || 0, clientErrors: r.client_errors || 0, unreachable: r.unreachable || 0,
    retries: fin(r.retries) ? String(r.retries) : 'not recorded',
    timeouts: fin(r.timeouts) ? String(r.timeouts) : 'not recorded',
    overhead: t && fin(t.cc_pre_p50_ms) ? { ccP50: t.cc_pre_p50_ms, ccP95: t.cc_pre_p95_ms, upP50: t.upstream_p50_ms, upP95: t.upstream_p95_ms, n: t.requests } : null,
    healthy: total > 0 && failed === 0,
    watch: failed === 0 ? 'any failed request' : `${failed} failed request${failed === 1 ? '' : 's'}: ${[
      r.rate_limited ? `${r.rate_limited} rate limited (429)` : '', r.server_errors ? `${r.server_errors} provider errors (5xx)` : '',
      r.client_errors ? `${r.client_errors} refused (4xx)` : '', r.unreachable ? `${r.unreachable} unreachable` : ''].filter(Boolean).join(', ')}`,
  }
}

/** Latency percentile tile words from the latest series point or the range figure; null when none recorded. */
export function latencyWords(points) {
  const p = (Array.isArray(points) ? points : []).filter((x) => x && fin(x.p95))
  if (!p.length) return null
  const last = p[p.length - 1]
  return { p50: last.p50, p95: last.p95, p99: last.p99 }
}
