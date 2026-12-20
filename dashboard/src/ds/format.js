// The ONE place that words money and time for people. Every page used to carry its own copy (six fmtUsd, three fmtWhen), so the same
// figure read "$0", "$0.00" and "<$0.01" on different pages and a time was local on one page and UTC on the next.
//
// Money: "$1,234.56"; under one cent "<$0.01" (or `digits` for a unit price that really is that small); zero "$0.00"; nothing known "—"
// (a caller may pass its own `empty`, e.g. "n/a"). Negative: "-$1.20".
// Time: the person's own time zone, always with its abbreviation ("Nov 14, 5:41 PM PST"; `year: true` adds the year), and the same
// instant in UTC for the hover (`utcTitle`). A caller that needs another zone passes `timeZone` (tests pass 'UTC' to be exact).

export const DASH = '—'

const finite = (v) => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v))

/** Money for a person. opts: digits (fixed decimals), empty (text for an unknown value), fine (decimals for a sub-cent value instead of "<$0.01"). */
export function fmtMoney(v, opts = {}) {
  if (!finite(v)) return opts.empty !== undefined ? opts.empty : DASH
  const n = Number(v)
  const a = Math.abs(n)
  const sign = n < 0 ? '-' : ''
  if (opts.digits != null) return `${sign}$${a.toLocaleString('en-US', { minimumFractionDigits: opts.digits, maximumFractionDigits: opts.digits })}`
  if (a > 0 && a < 0.01) return opts.fine ? `${sign}$${a.toFixed(opts.fine)}` : `${n < 0 ? '-' : ''}<$0.01`
  return `${sign}$${a.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

const toDate = (v) => {
  if (v instanceof Date) return v
  if (typeof v === 'number') return new Date(v < 1e12 ? v * 1000 : v)   // seconds or milliseconds
  const t = Date.parse(v || '')
  return Number.isNaN(t) ? null : new Date(t)
}

/** A moment as text with its zone: "Nov 14, 5:41 PM PST". Nothing known: `empty` ("—"). opts: year, seconds, timeZone, empty. */
export function fmtTime(v, opts = {}) {
  const d = toDate(v)
  if (!d || Number.isNaN(d.getTime())) return opts.empty !== undefined ? opts.empty : DASH
  const f = { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }
  if (opts.year) f.year = 'numeric'
  if (opts.seconds) f.second = '2-digit'
  if (opts.timeZone) f.timeZone = opts.timeZone
  return d.toLocaleString('en-US', f)
}

/** The same moment in UTC, for a hover or an export: "2026-11-14 17:41 UTC". */
export function utcTitle(v) {
  const d = toDate(v)
  return d && !Number.isNaN(d.getTime()) ? `${d.toISOString().slice(0, 16).replace('T', ' ')} UTC` : ''
}
