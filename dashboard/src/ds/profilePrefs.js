// Preferences kept on the account, applied to this browser. The account (server) is the source of truth; localStorage is the cache that
// makes the first paint right. A server value of `default`/`system` means "no choice made on the account": it never wipes a choice this
// browser already has. Choosing "Installation default" / "Follow my system" on the Profile page clears this browser's choice explicitly.
import { clearUiMode, setPrefSaver, setUiMode, writeTheme, clearTheme } from '../shell-modern/uiMode'
import { profileApi } from './profileApi'

/** Apply one account preference to this browser (never written back to the account). */
export function applyPreference(name, value, { clear = false } = {}) {
  if (name === 'ui_mode') {
    if (value === 'modern' || value === 'classic') setUiMode(value, { persist: false })
    else if (clear) clearUiMode()
  } else if (name === 'theme') {
    if (value === 'light' || value === 'dark') writeTheme(value, { persist: false })
    else if (clear) clearTheme()
  }
}

let started = false

/** After sign-in: keep later menu choices on the account, read the account's preferences and apply them. Resolves to the
 *  profile body (or null when there is none: an API-key session, an older server, a failed read). Never throws. */
export async function syncProfilePrefs() {
  if (!started) {
    started = true
    setPrefSaver((name, value) => { profileApi.save({ preferences: { [name]: value } }).catch(() => {}) })
  }
  try {
    const r = await profileApi.get()
    if (!r.ok || !r.body) return null
    for (const k of ['ui_mode', 'theme']) applyPreference(k, r.body.preferences && r.body.preferences[k])
    return r.body
  } catch { return null }
}
