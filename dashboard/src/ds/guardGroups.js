/* Guard strip presentation: repeated guard events of one kind are shown as one card. Presentation only - the kind,
   action, message and usd come from the API unchanged; nothing here decides a severity or a threshold. */

const PREFIX = 'AgentQila guard: '
const num = (v) => { const n = Number(v); return Number.isFinite(n) ? n : 0 }

/* Plain-words headline per finding kind (the engine's kind ids). */
export const KIND_TITLES = {
  session_usd: 'Session spend over the limit',
  subagent_usd: 'Subagent spend over the limit',
  day_usd: 'Daily spend over the limit',
  session_turns: 'Many turns in this session',
  loop: 'Repeated tool calls (loop)',
  no_progress: 'Repeated errors (no progress)',
  cache_loss_usd: 'Prompt cache re-written',
}

/* Kinds whose usd is the engine's prediction made before the response (never a bill). */
export const PREDICTED_KINDS = ['cache_loss_usd']
/* Kinds whose usd is a running total (session and day spend) at each firing: the group shows the peak, never a sum. */
export const LEVEL_KINDS = ['session_usd', 'builtin.session_usd', 'day_usd', 'builtin.day_usd']

export function stripPrefix(message) {
  const m = String(message == null ? '' : message)
  const old = 'Context Compiler guard: ' // messages stored before the rename
  return m.startsWith(PREFIX) ? m.slice(PREFIX.length) : m.startsWith(old) ? m.slice(old.length) : m
}

/* The cache-loss message reads "<cause>; this request re-caches ≈440,000 tokens (≈$1.72) - ...". */
export function recachedTokens(message) {
  const m = /re-caches\s*≈?\s*([\d,]+)\s*tokens/i.exec(String(message || ''))
  return m ? Number(m[1].replace(/,/g, '')) : null
}

function cause(message) {
  const s = stripPrefix(message)
  const i = s.indexOf(';')
  return (i < 0 ? s : s.slice(0, i)).trim()
}

export function kindTitle(kind, message) {
  if (kind === 'cache_loss_usd') {
    const c = cause(message).toLowerCase()
    if (/model/.test(c)) return 'Model changed, prompt cache re-written'
    if (/history|message|tool result|prefix/.test(c)) return 'Conversation history changed'
    if (/expired|ttl|idle/.test(c)) return 'Prompt cache expired'
  }
  return KIND_TITLES[kind] || String(kind || 'Guard event').replace(/_/g, ' ')
}

const ts = (e) => { const t = Date.parse(e && e.created_at); return Number.isNaN(t) ? 0 : t }

/* Bin occurrence times into `bins` counts between the first and last occurrence (oldest first). */
export function timelineBins(times, bins = 24) {
  const t = times.filter((x) => x > 0)
  if (!t.length) return []
  const lo = Math.min(...t), hi = Math.max(...t), span = hi - lo
  const out = new Array(bins).fill(0)
  for (const x of t) out[span ? Math.min(bins - 1, Math.floor(((x - lo) / span) * bins)) : bins - 1] += 1
  return out
}

/* events -> groups, newest group first. Group key = kind + action. `limit` rows in `latest`; `all` keeps every event. */
export function groupGuardEvents(events, limit = 5) {
  const by = new Map()
  for (const e of Array.isArray(events) ? events : []) {
    if (!e || typeof e !== 'object') continue
    const action = e.action === 'block' ? 'block' : 'warn'
    const key = `${e.kind || 'other'}:${action}`
    if (!by.has(key)) by.set(key, { key, kind: e.kind || 'other', action, items: [] })
    by.get(key).items.push(e)
  }
  const groups = [...by.values()].map((g) => {
    const items = g.items.slice().sort((a, b) => ts(b) - ts(a))
    const peak = LEVEL_KINDS.includes(g.kind)
    const totalUsd = peak ? Math.max(0, ...items.map((e) => num(e.usd))) : items.reduce((s, e) => s + num(e.usd), 0)
    const times = items.map(ts)
    const newest = items[0]
    return {
      key: g.key, kind: g.kind, action: g.action, predicted: PREDICTED_KINDS.includes(g.kind), peak, title: kindTitle(g.kind, newest.message),
      count: items.length, totalUsd, avgUsd: items.length ? totalUsd / items.length : 0,
      last: newest.created_at, message: stripPrefix(newest.message),
      bins: timelineBins(times),
      latest: items.slice(0, limit).map((e) => ({ created_at: e.created_at, usd: num(e.usd), tokens: recachedTokens(e.message), message: stripPrefix(e.message), action: e.action })),
      all: items,
    }
  })
  return groups.sort((a, b) => ts(b.all[0]) - ts(a.all[0]))
}

/* Spend-bar scale for a limit row already over its warn level: the bar spans up to the engine's next_warn_at (or
   block), the marker sits at the warn level. Null when there is nothing to scale. */
export function limitScale(l) {
  if (!l || !l.enabled || l.unit !== 'usd' || l.warn == null) return null
  const used = num(l.used), warn = num(l.warn), block = l.block == null ? null : num(l.block)
  if (!(warn > 0) || used < warn) return null
  const max = Math.max(used, warn, block || 0, l.next_warn_at == null ? 0 : num(l.next_warn_at))
  const ratio = used / warn
  const r = ratio >= 10 ? Math.round(ratio) : Math.round(ratio * 10) / 10
  return { fillPct: Math.min(100, (used / max) * 100), markerPct: (warn / max) * 100, ratio: r, ratioText: `${r}x the warn limit` }
}
