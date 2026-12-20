// The interface mode: 'modern' or 'classic'. Pure helpers (node --test covers them) plus the React hook.
// The person's own choice (localStorage) always wins; with no choice the server's default decides: the instance setting
// CC_MODERN_UI, which GET /api/catalog/context carries as `modern_ui` (Rust resolves it; this file only reads it).

export const UI_MODE_KEY = 'cc.ui-mode'
export const THEME_KEY = 'cc.modern-theme'
const EVENT = 'cc-ui-mode'

/** 'modern' | 'classic' for a stored or given value, else null. */
export const normalizeMode = (v) => (v === 'modern' || v === 'classic' ? v : null)

/** The mode in force: a valid stored choice, else the server default (`modern_ui === true` -> modern), else classic. */
export function resolveUiMode({ stored, serverDefault } = {}) {
  return normalizeMode(stored) || (serverDefault === true ? 'modern' : 'classic')
}

// The server's default (CC_MODERN_UI) arrives with GET /api/catalog/context, after the first paint. The last value seen is kept here so
// the next page load starts in the right frame at once, instead of showing Classic and then switching.
export const DEFAULT_KEY = 'cc.ui-mode-default'
export function readCachedDefault(store = storage()) {
  try { const v = store && store.getItem(DEFAULT_KEY); return v === 'modern' ? true : v === 'classic' ? false : undefined } catch { return undefined }
}
export function writeCachedDefault(isModern, store = storage()) {
  try { if (store && typeof isModern === 'boolean') store.setItem(DEFAULT_KEY, isModern ? 'modern' : 'classic') } catch { /* ignore */ }
}
/** True while the frame cannot be chosen yet: no remembered choice, no server default and no cached default. */
export const modeUndecided = ({ stored, serverDefault, cachedDefault } = {}) =>
  !normalizeMode(stored) && typeof serverDefault !== 'boolean' && typeof cachedDefault !== 'boolean'

let memory = null   // used when localStorage is blocked, so a choice still lasts for the page's life

function storage() {
  try { return typeof localStorage !== 'undefined' ? localStorage : null } catch { return null }
}

export function readStoredMode(store = storage()) {
  try { const v = normalizeMode(store && store.getItem(UI_MODE_KEY)); return v || memory } catch { return memory }
}

export function writeStoredMode(mode, store = storage()) {
  const m = normalizeMode(mode)
  if (!m) return false
  memory = m
  try { if (store) store.setItem(UI_MODE_KEY, m) } catch { /* blocked storage: the in-memory choice still holds */ }
  return true
}

// A choice made here is also kept on the account (Profile preferences) once ds/profilePrefs registers the saver. Applying a value
// that came FROM the account passes persist: false, so it is never written back.
let prefSaver = null
export const setPrefSaver = (fn) => { prefSaver = typeof fn === 'function' ? fn : null }
const saveChoice = (name, value) => { try { if (prefSaver) prefSaver(name, value) } catch { /* the local choice still holds */ } }

/** Choose a mode (remembered); every mounted useUiMode() follows. */
export function setUiMode(mode, { persist = true } = {}) {
  if (!writeStoredMode(mode)) return
  if (persist) saveChoice('ui_mode', mode)
  if (typeof window !== 'undefined' && window.dispatchEvent) window.dispatchEvent(new Event(EVENT))
}

/** Forget the choice (back to the server default); used by tests and the Features page's reset. */
export function clearUiMode(store = storage()) {
  memory = null
  try { if (store) store.removeItem(UI_MODE_KEY) } catch { /* ignore */ }
  if (typeof window !== 'undefined' && window.dispatchEvent) window.dispatchEvent(new Event(EVENT))
}

export const subscribeUiMode = (cb) => {
  if (typeof window === 'undefined') return () => {}
  window.addEventListener(EVENT, cb)
  window.addEventListener('storage', cb)
  return () => { window.removeEventListener(EVENT, cb); window.removeEventListener('storage', cb) }
}
export const uiModeSnapshot = () => readStoredMode() || ''

// ---- the modern theme (dark / light), remembered per browser; no choice follows the system ----
export const normalizeTheme = (v) => (v === 'light' || v === 'dark' ? v : null)
export function readTheme() {
  try { return normalizeTheme(storage() && storage().getItem(THEME_KEY)) } catch { return null }
}
const THEME_EVENT = 'cc-theme'
const themeChanged = () => { if (typeof window !== 'undefined' && window.dispatchEvent) window.dispatchEvent(new Event(THEME_EVENT)) }
export function writeTheme(t, { persist = true } = {}) {
  try { if (storage() && normalizeTheme(t)) storage().setItem(THEME_KEY, t) } catch { /* ignore */ }
  if (normalizeTheme(t) && persist) saveChoice('theme', t)
  themeChanged()
}
/** Forget this browser's theme choice: the modern shell follows the system again. */
export function clearTheme() {
  try { if (storage()) storage().removeItem(THEME_KEY) } catch { /* ignore */ }
  themeChanged()
}
export const subscribeTheme = (cb) => {
  if (typeof window === 'undefined') return () => {}
  window.addEventListener(THEME_EVENT, cb)
  return () => window.removeEventListener(THEME_EVENT, cb)
}
/** The theme in force: the stored choice, else the system's. */
export function resolveTheme() {
  return readTheme() || (typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
}
