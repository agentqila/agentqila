// How the trust badge looks. WHICH label a number carries (and what it means) is the server's answer, decided in Rust
// (cc_trust::labels); this file only gives each label its pill style and the words for the flags it may carry.
// Pure data + helpers (node --test).

export const LABEL_STYLE = {
  proxy_observed: { short: 'Observed', mark: 'obs', cls: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30' },
  shadow_measured: { short: 'Measured', mark: 'meas', cls: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30' },
  client_reported: { short: 'Reported (signed)', mark: 'rep', cls: 'bg-sky-500/10 text-sky-300 border-sky-500/30' },
  client_reported_unsigned: { short: 'Reported (unsigned)', mark: 'unsig', cls: 'bg-amber-500/10 text-amber-300 border-amber-500/30' },
  estimated: { short: 'Estimated', mark: 'est', cls: 'bg-gray-500/10 text-gray-300 border-gray-500/30' },
}

export const FLAG_TEXT = {
  unpriced: 'at least one model has no price in the table',
  counterfactual: 'what would have been sent is not measured, so the saving is an estimate',
  usage_estimated: 'part of the usage was estimated',
  price_table: 'priced from recorded tokens with the current price table',
  label_unavailable: 'the label could not be computed',
}

/** `{label, short, mark, cls, tip}` of a payload's trust object, or null when it carries none (nothing is invented). */
export function trustView(trust) {
  if (!trust || typeof trust.label !== 'string') return null
  const style = LABEL_STYLE[trust.label] || LABEL_STYLE.estimated
  const flags = (Array.isArray(trust.flags) ? trust.flags : []).map(f => FLAG_TEXT[f] || f)
  const short = trust.short || style.short
  const tip = `${short}. ${trust.reason || ''}${flags.length ? ` (${flags.join('; ')})` : ''}`.trim()
  return { label: trust.label, short, mark: style.mark, cls: style.cls, tip }
}
