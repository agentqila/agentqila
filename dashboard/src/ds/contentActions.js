// Destructive and sensitive actions of the console: restoring the original of vault-tokenized stored text and purging
// old data. The server decides, checks the permission and writes the audit row; this file shows an action only where
// it can work, builds the request and turns the answer into words. Nothing here keeps the restored text.

export const MAX_REASON = 400

/** Whether to offer "Restore original" for a stored content row, and why not. `show` false = no button at all. */
export function restoreOffer(content, isAdmin) {
  if (!content || content.protection !== 'tokenized') return { show: false, enabled: false, reason: '' }
  if (!content.restorable) return { show: true, enabled: false, reason: 'A secret was redacted in this text, so it cannot be restored losslessly.' }
  if (!isAdmin) return { show: true, enabled: false, reason: 'Needs the restore permission (admin role)' }
  return { show: true, enabled: true, reason: '' }
}

/** POST /api/content/{id}/restore. {ok:true, original, complete, unresolved} or {ok:false, message}. */
export async function restoreContent(fetcher, packetId, reason) {
  const text = String(reason || '').trim()
  if (!text) return { ok: false, message: 'Give a reason: it is written to the audit log.' }
  if (text.length > MAX_REASON) return { ok: false, message: `The reason is too long (at most ${MAX_REASON} characters).` }
  try {
    const r = await fetcher(`/api/content/${encodeURIComponent(packetId)}/restore`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason: text }) })
    let body = null
    try { body = await r.json() } catch { body = null }
    if (r.ok && body && body.restored) return { ok: true, original: String(body.original || ''), complete: body.complete !== false, unresolved: body.unresolved || 0 }
    const why = body && (body.reason || body.error || body.detail)
    return { ok: false, message: why ? `Not restored: ${why}` : `Not restored (HTTP ${r.status}).` }
  } catch (e) {
    return { ok: false, message: `Not restored: ${(e && e.message) || 'the server did not answer'}` }
  }
}

/** {days} or {error} from what was typed for the retention period. */
export function purgeDays(raw) {
  const t = String(raw ?? '').trim()
  if (!/^\d+$/.test(t)) return { error: 'Enter a whole number of days, at least 1.' }
  const days = Number(t)
  if (days < 1) return { error: 'Enter a whole number of days, at least 1.' }
  return { days }
}

/** POST /api/admin/purge?retention_days=N -> {ok, purged:{table:rows}, total, failed:[tables]} or {ok:false, message}. */
export async function purgeOld(fetcher, days) {
  try {
    const r = await fetcher(`/api/admin/purge?retention_days=${encodeURIComponent(days)}`, { method: 'POST' })
    let body = null
    try { body = await r.json() } catch { body = null }
    if (!r.ok || !body || body.error || !body.purged) return { ok: false, message: `Nothing was deleted: ${(body && (body.error || body.detail)) || `HTTP ${r.status}`}` }
    const entries = Object.entries(body.purged)
    return { ok: true, purged: body.purged, total: entries.reduce((a, [, n]) => a + Math.max(Number(n) || 0, 0), 0),
      failed: entries.filter(([, n]) => n < 0).map(([t]) => t) }
  } catch (e) {
    return { ok: false, message: `Nothing was deleted: ${(e && e.message) || 'the server did not answer'}` }
  }
}

/** One sentence for a purge result. */
export function purgeSentence(res, days) {
  if (!res.ok) return res.message
  const base = `Deleted ${res.total.toLocaleString('en-US')} row${res.total === 1 ? '' : 's'} older than ${days} day${days === 1 ? '' : 's'}.`
  return res.failed.length ? `${base} These tables could not be fully cleaned: ${res.failed.join(', ')}.` : base
}
