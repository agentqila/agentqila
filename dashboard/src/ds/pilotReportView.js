// Pilot value report page: pure helpers. The server (Rust cc-catalog report) decides every figure, estimate flag and
// "unavailable" reason; this only words them. Nothing here computes a number, and an unavailable figure is never shown as zero.

export const PILOT_PATH = '/governance/pilot-report'
export const DEFAULT_SINCE = '7d'
export const FALLBACK_SINCE_CHOICES = ['24h', '7d', '14d', '30d', '90d']

const nf = new Intl.NumberFormat('en-US')

/** The window picker's options: from the report (Rust) once loaded, else the same set. */
export const sinceChoices = r => (r && Array.isArray(r.since_choices) && r.since_choices.length ? r.since_choices : FALLBACK_SINCE_CHOICES)

const unavailable = reason => ({ text: 'Unavailable', note: reason || 'no data', available: false })

/** The four headline tiles: label, value text, an honest note. An unavailable figure says why; the cost always says estimate. */
export function headlineTiles(r) {
  if (!r) return []
  const t = r.tokens_saved || {}
  const c = r.cost_saved || {}
  const w = r.would_deny || {}
  const s = r.secrets_pii_caught || {}
  return [
    { key: 'tokens', label: 'Tokens saved', ...(t.available ? { text: nf.format(t.value), note: `${nf.format(r.runs_counted || 0)} runs counted`, available: true } : unavailable(t.reason)) },
    { key: 'cost', label: 'Cost saved (estimate)', ...(c.available ? { text: `$${Number(c.value).toFixed(2)}`, note: c.basis || 'an estimate, not an invoice', available: true } : unavailable(c.reason)) },
    { key: 'would_deny', label: 'Would be denied under enforce', ...(w.available ? { text: nf.format(w.value), note: 'recorded in observe mode; nothing was refused', available: true } : unavailable(w.reason)) },
    { key: 'caught', label: 'Secrets and personal data caught', ...(s.available ? { text: nf.format(s.total), note: `${nf.format(s.secrets)} requests with a secret, ${nf.format(s.pii)} with personal data`, available: true } : unavailable(s.reason)) },
  ]
}

/** Rows of a list figure ({available, value:[...], reason}): { rows } or { reason } or { empty: true }. */
export function listOf(fig) {
  if (!fig || !fig.available) return { reason: (fig && fig.reason) || 'no data' }
  return Array.isArray(fig.value) && fig.value.length ? { rows: fig.value } : { empty: true }
}

/** The period line. */
export const periodLine = r => (r && r.period ? `${r.period.label}` : '')

/** Where "Switch to enforce" goes: the existing control's path from the report, nothing else. The page never changes a mode. */
export const enforceTarget = r => ({ to: (r && r.enforce_path) || '/account/setup', note: (r && r.enforce_pointer) || 'the Setup page (/account/setup)' })

/** The words for a failed read. */
export function failureWords(status, data) {
  if (status === 422) return 'That window is not valid. Pick one from the list.'
  if (status === 403 || status === 401) return 'You do not have access to this report.'
  if (status === 503) return 'The report could not be read right now. The database may be unavailable.'
  return (data && data.error) ? `The report could not be loaded (${data.error}).` : 'The report could not be loaded.'
}
