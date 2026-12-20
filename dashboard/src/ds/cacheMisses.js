// Cache misses (Guard > Cache misses), from GET /api/cache-misses only. The server computes every count and sum
// (including "would have been blocked at $N"); this file only labels and formats them. Content-free: causes, counts, USD.

export const CAUSE_INFO = {
  ours: { label: 'Our own step', hint: 'An AgentQila step changed a prefix the provider held warm. Never blocked: the original prefix is sent instead when that is safe, otherwise it is recorded.' },
  system_changed: { label: 'System prompt changed', hint: 'The system prompt differs from the conversation\'s previous request (CLAUDE.md, a skill or settings edited mid-session).' },
  tools_changed: { label: 'Tools changed', hint: 'Tools were added, removed, changed or reordered since the previous request.' },
  model_changed: { label: 'Model changed', hint: 'Each model has its own cache, so a switch writes the whole prefix again.' },
  ttl_expired: { label: 'Cache expired', hint: 'The conversation was idle longer than the cache lifetime (5 minutes, or 1 hour when the request asks for it).' },
  history_edited: { label: 'History edited', hint: 'The caller sent an earlier message or tool result differently (cleared, compacted or edited).' },
  breakpoint_moved: { label: 'Breakpoint moved', hint: 'The content is the same, but no cache breakpoint reaches the cached entry any more.' },
  first_request: { label: 'First request', hint: 'Nothing earlier is known for this conversation, so nothing warm was lost. No extra cost is counted.' },
  unknown: { label: 'Unexplained', hint: 'The usage showed the provider rewrote the prefix, and the guard had predicted a hit.' },
}

import { fmtMoney } from './format.js'
import { firstDataNote } from './honestLabels.js'

export const causeLabel = (c) => (CAUSE_INFO[c] ? CAUSE_INFO[c].label : String(c || 'unknown'))

export function fmtUsd(n) {
  return fmtMoney(n, { empty: '-' })
}

export function fmtTokens(n) {
  const v = Number(n) || 0
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`
  if (v >= 1e3) return `${Math.round(v / 1e3)}k`
  return String(v)
}

/** A limit typed in the box: a number >= 0, else the default. */
export function parseLimit(text, fallback = 1) {
  const v = Number(String(text).trim().replace(/^\$/, ''))
  return Number.isFinite(v) && v >= 0 && v <= 100000 ? v : fallback
}

/** The misses that cost something: every cause except a first request. */
const isMiss = (r) => r.cause !== 'first_request'

/** The view model, or null without data. */
export function cacheMissModel(data) {
  if (!data || !Array.isArray(data.by_cause)) return null
  const rows = data.by_cause.map((r) => ({
    cause: r.cause, label: causeLabel(r.cause), hint: (CAUSE_INFO[r.cause] || {}).hint || '', count: r.count || 0,
    extra: r.extra_usd || 0, extraText: r.cause === 'first_request' ? 'none' : fmtUsd(r.extra_usd), tokens: fmtTokens(r.tokens),
    unpriced: r.unpriced || 0, wouldBlock: r.would_block || 0,
    observed: r.observed || 0, observedUsd: r.observed_usd || 0, stillHit: r.still_hit || 0,
  }))
  const misses = rows.filter(isMiss)
  const count = misses.reduce((a, r) => a + r.count, 0)
  const extra = misses.reduce((a, r) => a + r.extra, 0)
  const unpriced = misses.reduce((a, r) => a + r.unpriced, 0)
  const wouldBlock = rows.reduce((a, r) => a + r.wouldBlock, 0)
  const observed = misses.reduce((a, r) => a + r.observed, 0)
  const observedUsd = misses.reduce((a, r) => a + r.observedUsd, 0)
  const stillHit = misses.reduce((a, r) => a + r.stillHit, 0)
  const ours = rows.find((r) => r.cause === 'ours')
  const limit = Number(data.block_at)
  const share = (r) => (extra > 0 && isMiss(r) ? `${Math.round((100 * r.extra) / extra)}%` : '-')
  return {
    count, extra, extraText: fmtUsd(extra), observed, observedText: fmtUsd(observedUsd), stillHit,
    firstRowAt: data.first_row_at || null, dataSince: firstDataNote(data.first_row_at),
    predictedNote: `${count} predicted by the guard (${fmtUsd(extra)} if every one had happened); ${observed} observed: the response really read 0 cached tokens (${fmtUsd(observedUsd)}). ${stillHit} predicted misses still read the cache.`,
    unpriced, wouldBlock, limit, limitText: fmtUsd(limit),
    wouldBlockText: count ? `${wouldBlock} of ${count} misses would have been blocked at ${fmtUsd(limit)}` : 'No misses in this range.',
    unpricedNote: unpriced ? `${unpriced} miss${unpriced === 1 ? '' : 'es'} on a model with no price: counted, but their cost is unknown and they are never blocked.` : '',
    oursNote: ours && ours.count ? `${ours.count} time${ours.count === 1 ? '' : 's'} our own step would have rewritten a warm prefix (≈${ours.extraText}).` : '',
    rows: rows.map((r) => ({ ...r, share: share(r) })),
    convs: (data.top_conversations || []).map((c) => ({
      id: c.conversation_id, short: String(c.conversation_id || '').slice(0, 10), count: c.count || 0, extraText: fmtUsd(c.extra_usd),
      tokens: fmtTokens(c.tokens), cause: causeLabel(c.top_cause), runUrl: c.run_id ? `/runs/${c.run_id}` : '',
    })),
    actions: data.by_action || {},
    blocked: (data.by_action || {}).blocked || 0,
  }
}
