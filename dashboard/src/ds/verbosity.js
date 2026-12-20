// Visible text budget (owner feedback 2026-11-12): a field keeps its label plus at most a few words of help, a section its title plus one
// short line; anything longer is an explanation and goes in an InfoTip. A node (markup) counts as long.
export const VISIBLE_HELP_WORDS = 6
export const VISIBLE_HINT_WORDS = 8
export const wordCount = (t) => (typeof t === 'string' ? t.trim().split(/\s+/).filter(Boolean).length : Infinity)
export const isLong = (t, n = VISIBLE_HELP_WORDS) => !!t && wordCount(t) > n
export const VISIBLE_LEAD_WORDS = 15
/** Split an orientation text into the first sentence (visible, when it fits the budget) and the rest (for an InfoTip).
    A text over the budget with no short first sentence becomes all tooltip. Returns [lead, rest]. */
export function splitLead(text, n = VISIBLE_LEAD_WORDS) {
  if (typeof text !== 'string' || wordCount(text) <= n) return [text, '']
  const m = text.match(/^(.+?[.!?])\s+(.+)$/s)
  if (m && wordCount(m[1]) <= n) return [m[1], m[2]]
  return ['', text]
}
