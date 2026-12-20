// Compliance frameworks (ds/frameworksView.js; the older ds/complianceView.js is the Compliance page's): pure view helpers (node --test). The Rust core (cc-compliance) decides every status and percentage; these
// only name them, colour them and build the links. Wording rule: "readiness against the controls we can check", never "certified";
// "not assessed" is never shown as compliant.
import { fmtTime } from './format.js'
import { ADMIN_PAGES } from './adminLayout.js'

export const DISCLAIMER = 'Readiness against the controls we can check from this install. It is not a certification, an audit opinion or legal advice. A control that was not assessed is never counted as compliant.'

export const STATUS = {
  compliant: { label: 'Compliant', tone: 'ok', order: 4 },
  attested: { label: 'Attested', tone: 'info', order: 3 },
  needs_attention: { label: 'Needs attention', tone: 'warn', order: 1 },
  not_compliant: { label: 'Not compliant', tone: 'bad', order: 0 },
  not_assessed: { label: 'Not assessed', tone: 'off', order: 2 },
  not_applicable: { label: 'Not applicable', tone: 'off', order: 5 },
}

export const statusChip = (s) => STATUS[s] || { label: String(s || 'Unknown').replace(/_/g, ' '), tone: 'off', order: 9 }

/** Controls sorted so the ones that need work come first, then by reference. */
export const sortControls = (controls) => [...(controls || [])].sort((a, b) =>
  (statusChip(a.status).order - statusChip(b.status).order) || String(a.reference).localeCompare(String(b.reference), undefined, { numeric: true }))

/** The ring: radius, circumference and the dash length for a percentage (clamped 0..100). */
export function ringGeometry(pct, r = 34) {
  const p = Math.max(0, Math.min(100, Number(pct) || 0))
  const c = 2 * Math.PI * r
  return { r, c, dash: (c * p) / 100, pct: Math.round(p) }
}

export const ringTone = (pct, hasScan) => (!hasScan ? 'off' : pct >= 80 ? 'ok' : pct >= 50 ? 'warn' : 'bad')

export const ringLabel = (name, pct, hasScan) => (hasScan ? `${name}: ${Math.round(pct)} percent ready` : `${name}: not scanned yet`)

/** The link to the Admin page that fixes a control, for a mode; null when that page does not exist in the mode. */
export function fixLink(fix, mode) {
  const p = ADMIN_PAGES[fix]
  if (!p) return null
  const to = p[mode] || p.shared || p.local || p.plain || null
  return to ? { to, label: p.label } : null
}

/** What was read, in a short plain line: "privacy.mode = standard", or "no evidence". */
export function evidenceText(c) {
  if (!c || c.check !== 'automatic') return c && c.check === 'manual' ? 'Attestation' : ''
  if (c.evidence_value === null || c.evidence_value === undefined) return `${c.evidence_key}: not read`
  return `${c.evidence_key} = ${typeof c.evidence_value === 'string' ? c.evidence_value : JSON.stringify(c.evidence_value)}`
}

/** One line of counts for a scan or a latest summary. */
export function countsLine(counts) {
  if (!counts) return ''
  const bits = [
    [counts.compliant, 'compliant'], [counts.attested, 'attested'], [counts.needs_attention, 'need attention'],
    [counts.not_compliant, 'not compliant'], [counts.not_assessed, 'not assessed'],
  ].filter(([n]) => n > 0).map(([n, w]) => `${n} ${w}`)
  return bits.join(', ') || 'No controls'
}

export const whenText = (epoch) => (epoch ? fmtTime(epoch, { year: true }) : 'Never scanned')

/** Plain words for a refusal body from the compliance routes. */
export function refusalLine(out, status) {
  const code = out && (out.error || out.code)
  const map = {
    compliance_frameworks_off: 'Compliance frameworks are switched off. Turn them on under Features.',
    framework_not_enabled: 'Enable this framework for the scope first.',
    framework_coming_soon: 'This framework is coming and cannot be enabled yet.',
    not_attestable: 'Only controls that need a person can be attested.',
    note_required: 'Say what you checked: a note is required.',
    note_too_long: 'The note is too long (500 characters at most).',
    expiry_in_past: 'The expiry date must be in the future.',
    expiry_too_far: 'The expiry date is too far away (two years at most).',
    bad_expiry: 'The expiry is not a valid date.',
    who_required: 'The attestation needs a signed-in person.',
    no_scan_yet: 'Run a scan first.',
    scope_unavailable: 'That scope does not exist on this install.',
  }
  if (code && map[code]) return map[code]
  if (status === 403) return 'You do not administer this scope.'
  if (status === 503) return (out && out.error) || 'Compliance needs the database, or the change could not be audit-logged.'
  return (out && out.error) || 'The request failed.'
}

/** Default expiry for a new attestation: one year from `now`, as the YYYY-MM-DD an input shows. */
export const defaultExpiry = (now = new Date()) => {
  const d = new Date(now.getTime())
  d.setUTCFullYear(d.getUTCFullYear() + 1)
  return d.toISOString().slice(0, 10)
}

/** The compact summary for the Compliance page: [{id, name, pct, notCompliant, scanned}] of enabled, available frameworks. */
export function compactSummary(data) {
  return ((data && data.frameworks) || []).filter(f => f.status === 'available' && f.enabled).map(f => ({
    id: f.id, name: f.name, scanned: !!f.latest, pct: f.latest ? f.latest.readiness_pct : null,
    notCompliant: f.latest && f.latest.counts ? f.latest.counts.not_compliant : null,
  }))
}
