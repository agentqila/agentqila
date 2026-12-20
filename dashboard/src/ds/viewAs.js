// View as (spec docs/superpowers/specs/2026-11-23-view-granularity-audit.md, section 9): pure helpers and the browser-side
// state of an org admin's read-only preview of a lower role. Nothing here decides access: the server validates the session
// (X-CC-View-As) against the signed-in person on every request, resolves what the role sees (Rust `view_as`) and refuses every
// write (403 view_as_read_only). The remembered session id (sessionStorage, best effort) only lets a reload keep the banner.
import { orgNamed } from './orgTree.js'

export const VIEW_AS_KEY = 'cc_view_as'
export const KIND_NAMES = { org: 'Organization admin', department: 'Department admin', workspace_admin: 'Workspace admin', member: 'Plain member' }

/** The banner sentence: "Viewing as Department admin of Engineering, read-only." (the label is the server's, from Rust). */
export const bannerText = (s) => (s && s.label ? `Viewing as ${s.label}, read-only.` : '')

/** Whole minutes left (rounded up, never negative); null when the end is unknown. */
export function minutesLeft(expiresAt, now = Date.now()) {
  const end = Date.parse(expiresAt || '')
  if (!Number.isFinite(end)) return null
  return Math.max(0, Math.ceil((end - now) / 60000))
}

export const expired = (s, now = Date.now()) => !!s && Number.isFinite(Date.parse(s.expires_at || '')) && Date.parse(s.expires_at) <= now

/** Whether this person may start a preview, and the one-line reason when not (shown disabled, never hidden silently). */
export function canViewAs(ctx) {
  if (!ctx || ctx.mode !== 'shared') return { ok: false, reason: 'View as needs a shared install; a single-user install has one level.' }
  if (ctx.role !== 'admin') return { ok: false, reason: 'Only organization admins can view as another role.' }
  return { ok: true, reason: '' }
}

/** The one-line note on a leveled page whose switcher is not drawn. '' when the switcher is drawn or the page simply is not
 *  rolled up (nothing to explain). */
export function whyNoSwitcher({ ctx, options, state = 'ready' }) {
  if (ctx && ctx.mode && ctx.mode !== 'shared') return 'Single-user install: levels do not apply.'
  if (state !== 'ready' || !options || options.ok !== true) return ''
  const wide = (options.levels || []).filter(l => l !== 'user')
  if (wide.length <= 1 || options.collapsed === true) return 'You see your own workspace.'
  return ''
}

/** The roles an org admin may preview, from the levels answer of the page: the organization, each department, and for each
 *  workspace its admin and a plain member. `id` is the select value; `target` is what the server takes. */
export function roleChoices(options, orgName = '') {
  // the organization's own name labels its entry once it has one ("Organization admin of Acme"), like the department and workspace entries
  const out = [{ id: 'org', label: orgNamed(orgName) ? `${KIND_NAMES.org} of ${String(orgName).trim()}` : KIND_NAMES.org, target: { kind: 'org' } }]
  for (const d of (options && options.departments) || []) {
    out.push({ id: `department:${d.id}`, label: `${KIND_NAMES.department} of ${d.name}`, target: { kind: 'department', department: d.id } })
  }
  for (const w of (options && options.workspaces) || []) {
    out.push({ id: `workspace_admin:${w.id}`, label: `${KIND_NAMES.workspace_admin} of ${w.name}`, target: { kind: 'workspace_admin', workspace: w.id } })
    out.push({ id: `member:${w.id}`, label: `${KIND_NAMES.member} of ${w.name}`, target: { kind: 'member', workspace: w.id } })
  }
  return out
}

// -- the session in the browser ------------------------------------------------------------------------------------------

let current = null // {session, label, target, expires_at}
const listeners = new Set()

export const getViewAs = () => current
export const onViewAsChange = (f) => { listeners.add(f); return () => listeners.delete(f) }

export function setViewAsSession(s, storage) {
  current = s && s.session ? { session: s.session, label: s.label || '', target: s.target || null, expires_at: s.expires_at || '' } : null
  try {
    const st = storage || globalThis.sessionStorage
    if (current) st.setItem(VIEW_AS_KEY, JSON.stringify(current)); else st.removeItem(VIEW_AS_KEY)
  } catch { /* no storage: the preview lasts for this page load */ }
  listeners.forEach(f => f(current))
}

/** The session remembered by this tab (after a reload), or null; the server still decides whether it is alive. */
export function storedViewAs(storage) {
  try {
    const raw = (storage || globalThis.sessionStorage).getItem(VIEW_AS_KEY)
    const s = raw ? JSON.parse(raw) : null
    return s && typeof s.session === 'string' && typeof s.label === 'string' ? s : null
  } catch { return null }
}
