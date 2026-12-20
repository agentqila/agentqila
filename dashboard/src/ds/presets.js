// Pure helpers for the preset dropdown (GET /api/settings/presets). The preset table, the diff and the refusal are the core's;
// this only splits the diff into what the dashboard can save (registry settings) and what only `aq up --preset` sets.
import { saveInstanceSetting } from './instanceSettings.js'

/** Changes the dashboard can store now: registry settings that are editable and not locked by an environment variable. */
export const savableChanges = (preset, inst) => (preset?.changes || []).filter(c => inst[c.name] && !inst[c.name].locked)

/** Changes in the same diff that are not registry settings (governance mode, egress): set when the stack starts. */
export const startupChanges = (preset, inst) => (preset?.changes || []).filter(c => !inst[c.name])

/** Changes a locked setting keeps from applying. */
export const lockedChanges = (preset, inst) => (preset?.changes || []).filter(c => inst[c.name] && inst[c.name].locked)

/** One line per change: `NAME: from -> to`. */
export const changeLine = c => `${c.name}: ${c.from || '(unset)'} -> ${c.to}`

/** Save the savable changes one by one; stops at the first refusal. Resolves { error, saved }. */
export async function applyPreset(fetchFn, preset, inst, onSaved) {
  const saved = []
  for (const c of savableChanges(preset, inst)) {
    const r = await saveInstanceSetting(fetchFn, c.name, c.to, onSaved)
    if (r.error) return { error: `${c.name}: ${r.error}`, saved }
    saved.push(c.name)
  }
  return { error: '', saved }
}
