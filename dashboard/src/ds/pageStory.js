// Models of the page-story kit (plan 2026-11-08-every-page-tells-a-story s3): the headline (<PageStory>), the Why/Do strip
// (<WhyDo>) and the findings strip (<FindingsStrip>). Pure: no React.
import { pageWhy } from './pageWhy.js'
import { guideModel } from './guide.js'

export const NO_DATA_DEFAULT = 'No data recorded for this page yet.'
const BASES = new Set(['measured', 'estimated'])
const TONES = new Set(['ok', 'warn', 'bad', 'info', 'plain'])

/** {state: loading|error|nodata|story, text, tone, basis, vs}. With no data the honest reason is shown, never a zero. */
export function storyModel({ loading = false, error = '', data = null, story = null, noData = '' } = {}) {
  const out = (state, text, tone = 'plain', basis = '', vs = '') => ({ state, text, tone, basis, vs })
  if (loading && data == null) return out('loading', 'Loading...')
  if (error && data == null) return out('error', `Could not read this page's data: ${error}`, 'bad')
  const s = data != null && typeof story === 'function' ? story(data) : null
  if (!s || !s.text) return out('nodata', noData || NO_DATA_DEFAULT)
  return out('story', String(s.text), TONES.has(s.tone) ? s.tone : 'plain', BASES.has(s.basis) ? s.basis : '', s.vs ? String(s.vs) : '')
}

/** The story of a page from a {path: story(data)} registry (a /w/<ws> prefix and a query are ignored); null when none. */
export function storyFor(path, data, stories = {}) {
  const p = String(path || '').split('?')[0].split('#')[0].replace(/^\/w\/[^/]+/, '').replace(/\/+$/, '') || '/'
  const f = stories[p]
  return typeof f === 'function' ? f(data) : null
}

/** {why, kind, label, to, reason}: the page's PAGE_WHY sentence and its one primary action (guideModel rules). */
export function whyDoModel({ path = '', action = null, allowed = true, perm = '', denyReason = '', healthy = false, why = '' } = {}) {
  const w = why || (pageWhy(path) || {})
  const text = typeof w === 'string' ? w : [w.why, w.when].filter(Boolean).join(' ')
  const g = guideModel({ action, healthy, allowed, denyReason, perm: allowed === false ? perm : '' })
  return { why: text || '', kind: g.kind, label: g.label, to: g.to, reason: g.reason }
}

const SEV = { high: 0, medium: 1, low: 2 }
/** {state, items (top `limit` by severity), more, coverage}. An empty strip always says why (no silent green). */
export function findingsStripModel({ findings = null, coverage = null, loading = false, limit = 3 } = {}) {
  if (loading && !findings) return { state: 'loading', items: [], more: 0, coverage: 'Checking for findings...' }
  const list = (Array.isArray(findings) ? findings : []).slice().sort((a, b) => (SEV[a.severity] ?? 3) - (SEV[b.severity] ?? 3))
  const items = list.slice(0, limit)
  let cov = ''
  if (coverage && coverage.state === 'insufficient_data') cov = `Not enough data: ${coverage.reason || 'too few samples'}`
  else if (coverage && coverage.state === 'off') cov = `Detector off${coverage.reason ? `: ${coverage.reason}` : ''}`
  else if (coverage && coverage.state === 'ok') cov = items.length ? '' : `No open findings; ${coverage.detectors || 0} detectors ran`
  else if (!items.length) cov = 'Detectors for this domain are not wired yet, so no findings can be shown.'
  return { state: items.length ? 'findings' : 'empty', items, more: Math.max(0, list.length - items.length), coverage: cov }
}
