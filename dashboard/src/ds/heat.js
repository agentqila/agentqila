// Heat cell helper: a level 0-4 (the digit is always shown, so colour is never the only signal) plus the legend.
export const HEAT_LEVELS = [
  { level: 0, label: 'none', bg: 'rgba(255,255,255,0.04)', fg: '#6B7280' },
  { level: 1, label: 'low', bg: 'rgba(34,211,238,0.14)', fg: '#A5F3FC' },
  { level: 2, label: 'moderate', bg: 'rgba(34,211,238,0.30)', fg: '#A5F3FC' },
  { level: 3, label: 'high', bg: 'rgba(251,191,36,0.38)', fg: '#FDE68A' },
  { level: 4, label: 'very high', bg: 'rgba(248,113,113,0.45)', fg: '#FECACA' },
]
/** Level 0-4 of `value` against `max` (0 when empty/invalid; any positive value is at least 1). */
export function heatLevel(value, max) {
  if (!Number.isFinite(value) || !Number.isFinite(max) || value <= 0 || max <= 0) return 0
  return Math.min(4, Math.max(1, Math.ceil(value / max * 4)))
}
export const heatStyle = level => HEAT_LEVELS[Math.min(4, Math.max(0, level | 0))]
