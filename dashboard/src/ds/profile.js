// The Profile page's pure helpers (node --test covers them): what the page shows from GET /api/profile, how a failed call reads,
// and how a person's date and time preferences format a timestamp. The rules (what a password or value may be) are the Rust core's;
// nothing here decides them. Option lists arrive from the API (`options`), never from this file.

export const PROFILE_PATH = '/profile'

export const PREF_LABELS = {
  theme: 'Theme', ui_mode: 'Interface', landing_page: 'Landing page', time_zone: 'Time zone', date_format: 'Date format',
}
export const PREF_ORDER = ['theme', 'ui_mode', 'landing_page', 'time_zone', 'date_format']

/** One or two letters for the avatar: from the display name when there is one, else the username. */
export function initials(profile) {
  const src = String((profile && (profile.display_name || profile.username)) || 'U').trim()
  const words = src.split(/[\s._@-]+/).filter(Boolean)
  const out = words.length > 1 ? words[0][0] + words[1][0] : (words[0] || 'U').slice(0, 2)
  return out.toUpperCase()
}

/** The name to show: the display name, else the username. */
export const shownName = (p) => (p && (p.display_name || p.username)) || ''

/** The preferences that differ between the saved and the draft values (only these are sent). */
export function prefsChanged(saved, draft) {
  const out = {}
  for (const k of PREF_ORDER) if (draft && draft[k] !== undefined && (!saved || saved[k] !== draft[k])) out[k] = draft[k]
  return out
}

/** The identity fields that changed between the saved profile and the draft ({display_name, email}). */
export function identityChanged(saved, draft) {
  const out = {}
  for (const k of ['display_name', 'email']) if ((draft[k] ?? '') !== ((saved && saved[k]) ?? '')) out[k] = draft[k] ?? ''
  return out
}

/** Password rules with whether each one is currently broken: `broken` is the ids Rust returned (empty before an attempt). */
export function ruleRows(rules, broken) {
  const bad = new Set(Array.isArray(broken) ? broken : [])
  return (Array.isArray(rules) ? rules : []).map(r => ({ id: r.id, label: r.label, broken: bad.has(r.id) }))
}

/** What the client can say before sending: both fields filled and the confirmation equal. Strength is Rust's, after sending. */
export function passwordFormProblem({ current, next, confirm }) {
  if (!current) return 'Enter your current password.'
  if (!next) return 'Enter a new password.'
  if (next !== confirm) return 'The new password and its confirmation differ.'
  return ''
}

/** The sentence for a failed profile call (status and parsed body). Never echoes anything the person typed. */
export function failureWords(status, body) {
  const b = body && typeof body === 'object' ? body : {}
  if (status === 429) return 'Too many attempts. Wait a minute and try again.'
  if (status === 403 && b.error === 'current_password_wrong') return 'The current password is not right.'
  if (status === 422 && b.error === 'weak_password') return 'The new password does not meet the rules below.'
  if (status === 422 && b.fields && typeof b.fields === 'object') return Object.values(b.fields).join('; ')
  if (status === 422 && b.error) return String(b.error)
  if (status === 404 && b.error === 'no_profile') return 'This sign-in is not a person\'s account, so it has no profile.'
  if (status === 401) return 'You are signed out. Sign in again.'
  if (status === 403) return 'You are not allowed to do that.'
  if (status === 503) return (b.error && String(b.error)) || 'The server could not do that right now. Nothing was changed. Try again.'
  return (b.error && String(b.error)) || `The request failed (${status}).`
}

/** A unix time (seconds) as text under the person's time zone and date format; '' for none. */
export function formatWhen(seconds, prefs = {}) {
  if (!seconds) return ''
  const d = new Date(Number(seconds) * 1000)
  if (Number.isNaN(d.getTime())) return ''
  const tz = prefs.time_zone && prefs.time_zone !== 'browser' ? prefs.time_zone : undefined
  const fmt = prefs.date_format || 'browser'
  try {
    const time = new Intl.DateTimeFormat('en-GB', { timeZone: tz, hour: '2-digit', minute: '2-digit', hour12: false }).format(d)
    if (fmt === 'browser') return new Intl.DateTimeFormat(undefined, { timeZone: tz, dateStyle: 'medium', timeStyle: 'short' }).format(d)
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-GB', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit' })
      .formatToParts(d).map(p => [p.type, p.value]))
    const date = fmt === 'iso' ? `${parts.year}-${parts.month}-${parts.day}` : fmt === 'mdy' ? `${parts.month}/${parts.day}/${parts.year}` : `${parts.day}/${parts.month}/${parts.year}`
    return `${date} ${time}`
  } catch {
    return d.toISOString()
  }
}

/** The route a landing preference opens: from the API's option list (`path`), '/' when unknown. */
export function landingPath(options, value) {
  const list = options && options.landing_page && Array.isArray(options.landing_page.options) ? options.landing_page.options : []
  const hit = list.find(o => o.value === value)
  return (hit && hit.path) || '/'
}

/** Rows of the Access section: the org role, then each workspace with the person's role in it. */
export function accessRows({ role, workspaces }) {
  const rows = [{ key: 'org', scope: 'Organization', role: role || 'viewer', to: null }]
  for (const w of Array.isArray(workspaces) ? workspaces : []) {
    rows.push({ key: w.id, scope: w.name || w.id, role: w.ws_role || 'member', to: `/w/${encodeURIComponent(w.id)}`,
      department: w.department_name || w.department || '' })
  }
  return rows
}

/** Recent actions of this person from the audit rows (newest first): at most `n`. */
export function myRecentActions(rows, username, n = 8) {
  return (Array.isArray(rows) ? rows : []).filter(r => r && r.actor === username).slice(0, n)
}

/** Where the People page is: the Account console when the workspace shell is on, else the local admin area. */
export function peoplePath(shellOn) {
  return shellOn ? '/account/users' : '/admin/users'
}

const LANDING_DONE = 'cc.landing-done'

/** The route to open once, when the app starts at `/` and the account names another landing page. null: stay. */
export function landingTarget(profile, pathname) {
  if (!profile || pathname !== '/') return null
  const want = profile.preferences && profile.preferences.landing_page
  if (!want || want === 'overview') return null
  try { if (typeof sessionStorage !== 'undefined' && sessionStorage.getItem(LANDING_DONE)) return null } catch { /* no storage: still once per page load */ }
  const to = landingPath(profile.options, want)
  return to && to !== '/' ? to : null
}

export function markLandingDone() {
  try { if (typeof sessionStorage !== 'undefined') sessionStorage.setItem(LANDING_DONE, '1') } catch { /* ignore */ }
}
