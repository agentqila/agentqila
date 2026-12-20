// Spend as the scope tree shows it: short enough to never push the "$" out of a row, with the exact value one hover away.
const trim = (n, d) => String(Number(n.toFixed(d)))

/** <10 "$1.23", <100 "$12.3", <1000 "$123", >=1000 "$2.5k", >=1,000,000 "$1.2M". Negative, NaN and missing read as "$0.00". */
export function compactUsd(v) {
  const x = Number(v)
  if (!Number.isFinite(x) || x <= 0) return '$0.00'
  if (x < 10 && Number(x.toFixed(2)) < 10) return `$${x.toFixed(2)}`
  if (x < 100 && Number(x.toFixed(1)) < 100) return `$${x.toFixed(1)}`
  if (x < 1000 && Math.round(x) < 1000) return `$${Math.round(x)}`
  if (x < 1e6 && Number((x / 1e3).toFixed(1)) < 1000) return `$${trim(x / 1e3, 1)}k`
  const m = x / 1e6
  return m >= 100 ? `$${Math.round(m)}M` : `$${trim(m, 1)}M`
}

/** The exact figure for the tooltip: "$2,504.31". */
export function exactUsd(v) {
  const x = Number(v)
  const n = Number.isFinite(x) ? x : 0
  return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}
