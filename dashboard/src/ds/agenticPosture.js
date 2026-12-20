// Admin console > Agentic security posture (ds/agenticPosture.js): pure view helpers (node --test). The Rust core (cc-compliance posture)
// decides every criterion status and every risk status; nothing here computes one. This only names, colours, groups and links them.
// Wording rule: Covered / Partial / Gap / Not assessed for a risk; Met / Partly met / Not met / Attested / Not attested / Not assessed for a
// criterion. Never "compliant" or "passed": the OWASP list is a risk taxonomy, not a standard, so this is a posture check.
import { evidenceText, fixLink } from './frameworksView.js'

export const POSTURE_TITLE = 'Agentic security posture'

export const RISK_STATUS = {
  covered: { label: 'Covered', tone: 'ok' },
  partial: { label: 'Partial', tone: 'warn' },
  gap: { label: 'Gap', tone: 'bad' },
  not_assessed: { label: 'Not assessed', tone: 'off' },
}

export const CRITERION_STATUS = {
  met: { label: 'Met', tone: 'ok', order: 4 },
  attested: { label: 'Attested', tone: 'info', order: 3 },
  partly_met: { label: 'Partly met', tone: 'warn', order: 1 },
  not_met: { label: 'Not met', tone: 'bad', order: 0 },
  not_attested: { label: 'Not attested', tone: 'bad', order: 0 },
  not_assessed: { label: 'Not assessed', tone: 'off', order: 2 },
  not_applicable: { label: 'Not applicable', tone: 'off', order: 5 },
}

export const riskChip = (s) => RISK_STATUS[s] || { label: 'Not assessed', tone: 'off' }
export const criterionChip = (s) => CRITERION_STATUS[s] || { label: 'Not assessed', tone: 'off', order: 9 }

/** Criteria grouped by area, in the pack's area order, empty areas left out; within an area the ones that need work come first. */
export function groupByArea(scan) {
  const rows = (scan && scan.criteria) || []
  return ((scan && scan.areas) || []).map(a => ({
    id: a.id, title: a.title,
    rows: rows.filter(c => c.area === a.id).sort((x, y) => criterionChip(x.status).order - criterionChip(y.status).order),
  })).filter(g => g.rows.length)
}

/** One line of what backs a criterion's status. */
export function evidenceLine(c) {
  if (!c) return ''
  if (c.check === 'manual') {
    if (c.status === 'attested') return c.attestation ? `Attested by ${c.attestation.by}` : 'Attested'
    if (c.status === 'not_applicable') return 'Marked not applicable'
    return 'No automatic evidence exists: a person must attest'
  }
  if (c.evidence_value === null || c.evidence_value === undefined) return c.evidence_key ? `${c.evidence_key}: no evidence available` : 'No evidence available'
  return evidenceText(c)
}

/** The fix link of a criterion: only where there is something to fix, and never for a person-attested one (its action is Attest). */
export function fixTarget(c, mode) {
  if (!c || c.check === 'manual' || c.status === 'met' || c.status === 'attested' || c.status === 'not_applicable') return null
  return fixLink(c.fix, mode)
}

/** The ten risk cards, in ASI order: [{id, title, chip, line, drivers}]. `line` says how many of its criteria hold. */
export function riskCards(scan) {
  return [...((scan && scan.risks) || [])].sort((a, b) => String(a.id).localeCompare(String(b.id), undefined, { numeric: true })).map(r => {
    const drivers = r.criteria || []
    const held = drivers.filter(d => d.status === 'met' || d.status === 'attested').length
    return { id: r.id, title: r.title, chip: riskChip(r.status), line: `${held} of ${drivers.length} criteria ${drivers.length === 1 ? 'holds' : 'hold'}`, drivers }
  })
}

/** `{covered, partial, gap, other}` over the cards, for the one-line summary. */
export function riskTally(cards) {
  const t = { covered: 0, partial: 0, gap: 0, other: 0 }
  for (const c of cards) {
    const l = c.chip.label
    if (l === 'Covered') t.covered++
    else if (l === 'Partial') t.partial++
    else if (l === 'Gap') t.gap++
    else t.other++
  }
  return t
}

export const tallyLine = (t) => `${t.covered} covered, ${t.partial} partial, ${t.gap} gap, ${t.other} not assessed`

/** The state of the page: `error`, `loading`, `empty` (a scan with no criteria) or `ready`. */
export function postureState({ data, err }) {
  if (err) return 'error'
  if (!data) return 'loading'
  if (!data.criteria || !data.criteria.length) return 'empty'
  return 'ready'
}

/** The ASI chips of a criterion: just the ids, in order. */
export const riskTags = (c) => [...((c && c.risks) || [])].sort((a, b) => String(a).localeCompare(String(b), undefined, { numeric: true }))

// ---- "Turn on": a not-met criterion that ONE registry setting satisfies (the Rust pack names it as `enable: {setting, value, label}`) ----

const NEEDS_WORK = new Set(['not_met', 'partly_met'])

/** Whether a criterion gets a "Turn on" button. `setting` is its item from GET /api/settings/instance (null when unknown or not
 * readable); `canWrite` is whether this person can change settings. `{show, label, why?, applies}`; `why` is only a plain reason
 * worth showing (locked by the environment), never for a viewer. */
export function enableAction(c, setting, canWrite) {
  const none = { show: false, label: '', applies: '' }
  if (!c || !c.enable || !c.enable.setting || !NEEDS_WORK.has(c.status) || !canWrite || !setting) return none
  const applies = setting.applies === 'restart' ? 'restart' : 'live'
  if (setting.locked) return { ...none, applies, why: 'Set by an environment variable on the server, so it cannot be turned on here. Whoever runs the server can change it there.' }
  if (setting.editable === false) return { ...none, applies }
  return { show: true, label: 'Turn on', applies }
}

const WHAT_CHANGES = {
  CC_ANOMALY: { title: 'Turn on the incident detector?',
    what: 'The incident detector will start checking for unusual agent behaviour every few minutes and open incidents.',
    note: 'Where incidents are sent is set separately: Admin console > Incident detector.' },
}

/** The confirm dialog's words: `{title, lines}`: what changes, when it applies, any note. */
export function enableConfirm(c, setting) {
  const name = c && c.enable ? c.enable.setting : ''
  const w = WHAT_CHANGES[name] || { title: `${(c && c.enable && c.enable.label) || 'Turn this on'}?`, what: `This turns on the setting that satisfies "${(c && c.statement) || 'this criterion'}".` }
  const when = setting && setting.applies === 'restart' ? 'It takes effect after a restart of the dashboard and the proxy.' : 'It takes effect right away; no restart is needed.'
  return { title: w.title, lines: [w.what, when, ...(w.note ? [w.note] : []), 'The change is written to the audit log.'] }
}

/** The success notice after a confirmed Turn on, built from how the setting applies (live: the posture check was re-run; restart: it waits). */
export function enableDoneWords(c, setting) {
  if (setting && setting.applies === 'restart') return 'The setting was saved and takes effect after a restart. The change is in the audit log.'
  const raw = String((setting && setting.label) || (c && c.enable && c.enable.label) || 'setting').replace(/^Turn on (the )?/i, '')
  return `The ${raw.charAt(0).toLowerCase()}${raw.slice(1)} is on. The posture check was run again and the change is in the audit log.`
}

/** Plain words for a refused PUT /api/settings/instance/{name}; nothing raw from the server, no retry loop. */
export function enableFailWords(status, reason) {
  const r = String(reason || '')
  if (status === 409 && r === 'locked') return 'This setting is fixed by an environment variable on the server, so nothing was changed. Whoever runs the server can change it there.'
  if (status === 409 && r === 'managed_elsewhere') return 'This setting is changed on its own page, so nothing was changed here.'
  if (status === 409 && r === 'encryption_key_missing') return 'This install has no unlock key for stored secrets yet, so nothing was changed. Ask an administrator.'
  if (status === 422 && /installation|ceiling/i.test(r)) return 'The server installation does not allow this setting to be turned on, so nothing was changed. Whoever runs the server can lift that limit.'
  if (status === 422) return 'The server refused this value, so nothing was changed.'
  if (status === 403 || status === 401) return 'You do not have permission to change settings, so nothing was changed. Ask an administrator.'
  if (status === 503) return 'Settings cannot be changed right now because the server has no writable database, so nothing was changed.'
  if (status === 0) return 'Could not reach the server, so nothing was changed.'
  return 'The server did not accept the change, so nothing was changed. If it keeps happening, ask an administrator.'
}
