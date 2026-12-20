// Reading-guide model for <Guide>: 'Answers' (what the figure tells you), 'Watch for' (when to worry) and exactly one
// action. A healthy figure says 'No action needed'; a viewer without the privilege sees the action disabled, with why.
/** @returns {{answers:string, watch:string, kind:'action'|'none'|'denied'|'confirm', label:string, to:string, reason:string}} */
export function guideModel({ answers = '', watch = '', action = null, healthy = false, allowed = true, denyReason = '', perm = '', confirm = false } = {}) {
  const base = { answers: String(answers || ''), watch: String(watch || '') }
  if (healthy || !action || !action.label) return { ...base, kind: 'none', label: 'No action needed', to: '', reason: '' }
  if (allowed === false || perm) return { ...base, kind: 'denied', label: action.label, to: '', reason: denyReason || (perm ? `Needs ${perm} privilege` : 'Ask an admin for access') }
  if (confirm) return { ...base, kind: 'confirm', label: action.label, to: action.to || '', reason: '' }
  return { ...base, kind: 'action', label: action.label, to: action.to || '', reason: '' }
}
