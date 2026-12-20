// Data handled strip model, from GET /api/data-handled only. Pattern rules find personal data and secrets; the other
// classes (public, internal, regulated) are not detected anywhere, so they read 'not tracked', never a guessed 0.
const fin = x => typeof x === 'number' && Number.isFinite(x)
const n = x => (fin(x) ? x : 0)

export const NOTE = 'Detected by pattern rules, not a legal classification.'
export const CLASSES = [
  { id: 'public', label: 'Public' },
  { id: 'internal', label: 'Internal' },
  { id: 'personal', label: 'Personal data' },
  { id: 'secret', label: 'Secret' },
  { id: 'regulated', label: 'Regulated' },
]

function summarise(requests, handling) {
  if (!requests) return 'none seen'
  return `${requests} request${requests === 1 ? '' : 's'}: ${handling.filter(h => h.count > 0).map(h => `${h.count} ${h.label}`).join(', ')}`
}

/** The Trend cell of a class: {now, previous, text} from the server's counts of the window and the one before, or null when
    the server did not send them. No verdict is drawn here; both counts are shown. */
function trendOf(t, key) {
  const x = t && t[key]
  if (!x || !fin(x.now) || !fin(x.previous)) return null
  return { now: x.now, previous: x.previous, text: `${x.now} now, ${x.previous} in the window before` }
}

/** -> {note, window, classes:[{id,label,tracked,requests,detections,handling:[{label,count}],text}], tokenization:
    {tokenized, restored, vault:'on'|'off', vault_tokens, stored_redacted}|null}. d null/invalid: every class not tracked. */
export function dataHandledModel(d) {
  const ok = !!(d && typeof d === 'object' && d.personal_data && d.secret)
  const classes = CLASSES.map(c => {
    if (!ok || (c.id !== 'personal' && c.id !== 'secret')) return { ...c, tracked: false, requests: null, detections: null, handling: [], text: 'not tracked' }
    if (c.id === 'personal') {
      const p = d.personal_data
      const handling = [{ label: 'passed', count: n(p.passed) }, { label: 'redacted', count: n(p.redacted) }, { label: 'blocked', count: n(p.blocked) }]
      return { ...c, tracked: true, requests: n(p.requests), detections: n(p.detections), handling, trend: trendOf(d.trend, 'personal_data'), text: summarise(n(p.requests), handling) }
    }
    const s = d.secret
    const other = Math.max(0, n(s.requests) - n(s.blocked))
    const handling = [{ label: 'blocked', count: n(s.blocked) }, { label: 'other (handling not recorded)', count: other }]
    return { ...c, tracked: true, requests: n(s.requests), detections: n(s.detections), handling, trend: trendOf(d.trend, 'secret'), text: summarise(n(s.requests), handling) }
  })
  const tokenization = ok ? { tokenized: n(d.stored && d.stored.tokenized), restored: n(d.restored), vault: d.vault_key ? 'on' : 'off',
    vault_tokens: n(d.vault_tokens), stored_redacted: n(d.stored && d.stored.redacted) } : null
  return { note: NOTE, window: ok && fin(d.days) ? `last ${d.days} days` : '', classes, tokenization }
}

/** Guide props for the strip: personal data that passed unchanged is the thing to act on. */
export function dataHandledGuide(m, to) {
  const p = m && m.classes.find(c => c.id === 'personal')
  const passed = p && p.tracked ? (p.handling.find(h => h.label === 'passed') || { count: 0 }).count : 0
  const base = { answers: 'What sensitive data did traffic carry, and what happened to it?', watch: 'personal data that passed unchanged' }
  return passed > 0 ? { ...base, action: { label: 'Review Guard rules', to } } : { ...base, healthy: true }
}

export const HANDLING = [
  { key: 'passed', label: 'Passed unchanged', color: '#3B82F6' },
  { key: 'redacted', label: 'Redacted (removed)', color: '#A78BFA' },
  { key: 'tokenized', label: 'Tokenized (swapped, restorable)', color: '#22D3EE' },
  { key: 'blocked', label: 'Blocked (request stopped)', color: '#EF4444' },
]

/** Table rows of the strip: one per class tag. parts[i].count is null where the handling is not recorded for that class
    (never a guessed 0); `unseen` is the part of the detections whose handling is not recorded. tokenized is never
    recorded per class (counted in total only). */
export function dataHandledRows(m) {
  return (m ? m.classes : []).map(c => {
    if (!c.tracked) return { id: c.id, tag: c.id === 'personal' ? 'personal-data' : c.id, tracked: false, seen: null, parts: HANDLING.map(h => ({ ...h, count: null })), text: 'No data available: this class is not detected yet', unseen: 0 }
    const get = k => (c.handling.find(h => h.label === k) || { count: 0 }).count
    const other = c.handling.filter(h => h.label.startsWith('other')).reduce((a, h) => a + h.count, 0)
    const parts = [
      { ...HANDLING[0], count: c.id === 'secret' ? null : get('passed') },
      { ...HANDLING[1], count: c.id === 'secret' ? null : get('redacted') },
      { ...HANDLING[2], count: null },
      { ...HANDLING[3], count: get('blocked') },
    ]
    const known = parts.filter(p => p.count !== null).map(p => `${p.key} ${p.count}`)
    return { id: c.id, tag: c.id === 'personal' ? 'personal-data' : c.id, tracked: true, seen: c.requests, trend: c.trend || null, detections: c.detections, parts, unseen: other,
      text: `${known.join(' · ')}${other ? ` · ${other} other (handling not recorded)` : ''} · tokenized not recorded per class` }
  })
}

/** Tokenization line: tokenized, restored, vault, and how many were not restored (tokenized - restored, never below 0). */
export function tokenizationLine(t) {
  if (!t) return null
  const notRestored = Math.max(0, t.tokenized - t.restored)
  return { tokenized: t.tokenized, restored: t.restored, vault: t.vault, notRestored }
}
