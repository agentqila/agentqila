// Guard, "Run limits": the per-setting warn/block thresholds of GET /api/guard/settings. The server validates the
// numbers (ranges per unit); this file only turns what is typed into the body it expects and says what changed.

const UNIT_WORDS = { usd: 'US dollars', turns: 'turns', repeats: 'repeats', errors: 'errors' }

/** A row to draw from one server row. */
export function settingRow(s) {
  const unit = UNIT_WORDS[s.unit] || String(s.unit || '')
  const show = v => (v === null || v === undefined ? 'off' : s.unit === 'usd' ? `$${Number(v).toFixed(2)}` : String(v))
  const d = s.default || {}
  return {
    scope: s.scope, label: s.label, unit, custom: !!s.custom, enabled: s.enabled !== false,
    warn: s.warn ?? null, block: s.block ?? null,
    text: { warn: show(s.warn), block: show(s.block), defWarn: show(d.warn), defBlock: show(d.block) },
  }
}

/** The draft fields (strings) a row starts editing with. */
export function draftOf(row) {
  return { warn: row.warn === null ? '' : String(row.warn), block: row.block === null ? '' : String(row.block), enabled: row.enabled }
}

/** {body} for the PUT, or {error}. Blank = that level off. The server checks the ranges and says so if they are wrong. */
export function settingBody(draft) {
  const one = (name, raw) => {
    const t = String(raw ?? '').trim()
    if (t === '') return { value: null }
    const n = Number(t)
    if (!Number.isFinite(n)) return { error: `${name} must be a number, or empty to switch it off` }
    return { value: n }
  }
  const w = one('Warn', draft.warn)
  if (w.error) return { error: w.error }
  const b = one('Block', draft.block)
  if (b.error) return { error: b.error }
  if (w.value !== null && b.value !== null && b.value < w.value) return { error: 'Block must be at least warn' }
  return { body: { warn: w.value, block: b.value, enabled: draft.enabled !== false } }
}

/** Has the draft changed from the row? */
export function isDirty(row, draft) {
  const r = settingBody(draft)
  return !r.body || r.body.warn !== row.warn || r.body.block !== row.block || r.body.enabled !== row.enabled
}
