// Output spend split into thinking / acting / answering (the account cost API's output_split). Pure: every figure is
// the server's; this only turns it into bar segments, a note and table rows. Claude figures are estimates.

const PARTS = [['thinking', 'Thinking'], ['acting', 'Acting (tool calls)'], ['answering', 'Answering']]

function n(v) {
  const x = Number(v)
  return Number.isFinite(x) && x > 0 ? x : 0
}

function splitTokens(split) {
  return PARTS.reduce((s, [k]) => s + n(split && split[`${k}_tokens`]), 0)
}

// [{key, label, tokens, usd, pct}] with whole-number pct of the split tokens summing to 100 (largest remainder);
// [] when nothing was split, so unsplit data never reads as "0% thinking".
export function splitBar(split) {
  const total = splitTokens(split)
  if (!total) return []
  const segs = PARTS.map(([key, label]) => {
    const tokens = n(split[`${key}_tokens`])
    const exact = (tokens / total) * 100
    return { key, label, tokens, usd: n(split[`${key}_usd`]), pct: Math.floor(exact), frac: exact - Math.floor(exact) }
  })
  let left = 100 - segs.reduce((s, x) => s + x.pct, 0)
  for (const s of [...segs].sort((a, b) => b.frac - a.frac)) {
    if (left <= 0) break
    s.pct += 1
    left -= 1
  }
  return segs.map(({ frac, ...rest }) => rest)
}

// True when the API reported an output_split at all (an old API omits the key); present-but-empty still counts.
export function hasSplitData(totals) {
  return !!totals && typeof totals === 'object' && totals.output_split !== undefined && totals.output_split !== null
}

export function tokenCount(v) {
  return Math.round(n(v)).toLocaleString('en-US')
}

export function splitNote(split) {
  if (!split || typeof split !== 'object') return ''
  const parts = []
  if (n(split.estimated_share) > 0) parts.push('Thinking is estimated for Anthropic models (the provider does not report it separately).')
  const un = n(split.unsplit_tokens)
  if (un > 0) parts.push(`${tokenCount(un)} tokens not split (recorded before this feature).`)
  return parts.join(' ')
}

export function harnessLabel(h) {
  return h === '' || h === null || h === undefined ? 'before split tracking' : String(h)
}

// Table rows for by_model / by_harness: kind is 'model' or 'harness'. A row with no split tokens shows "—", not 0%.
export function splitRows(list, kind) {
  if (!Array.isArray(list)) return []
  return list.map((r, i) => {
    const bar = splitBar(r)
    const pct = k => { const s = bar.find(b => b.key === k); return s ? s.pct : null }
    const raw = kind === 'harness' ? r.harness : r.model
    return {
      key: `${kind}-${i}`,
      name: kind === 'harness' ? harnessLabel(raw) : (raw || 'unknown model'),
      thinkingPct: pct('thinking'), actingPct: pct('acting'), answeringPct: pct('answering'),
      thinkingUsd: n(r.thinking_usd), actingUsd: n(r.acting_usd), answeringUsd: n(r.answering_usd),
      note: splitNote(r),
    }
  })
}
