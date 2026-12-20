// Pure helpers of Account › Data plane (C3 R3 scale-out): the proxy replicas, their liveness and readiness, snapshot
// versions, sync numbers and key agreement. Nothing here decides anything: the server computes liveness and the key
// mismatch (GET /api/account/dataplane); this only words it and shapes the rows.

export const KEY_LABELS = { checkpoint: 'Checkpoint key', single_use: 'Single-use key', vault: 'Vault key' }

export function keyLabel(name) {
  return Object.hasOwn(KEY_LABELS, name) ? KEY_LABELS[name] : String(name)
}

// 'live' | 'silent' for the State column; a replica is live while its heartbeat is recent (the server says).
export function replicaState(r) {
  return r && r.live ? 'live' : 'silent'
}

// StatusBadge status + label for a replica row: a silent one is stale; a live one is ok when ready, else warning.
export function stateBadge(r) {
  if (!r || !r.live) return { status: 'stale', label: 'Silent' }
  if (r.key_mismatch && r.key_mismatch.length) return { status: 'error', label: 'Keys differ' }
  return r.ready ? { status: 'ok', label: 'Ready' } : { status: 'warning', label: 'Not ready' }
}

export function ageText(s) {
  if (s === null || s === undefined || !Number.isFinite(Number(s))) return '—'
  const n = Number(s)
  if (n < 60) return `${n.toFixed(n < 10 ? 1 : 0)} s ago`
  if (n < 3600) return `${Math.floor(n / 60)} min ago`
  if (n < 86400) return `${Math.floor(n / 3600)} h ago`
  return `${Math.floor(n / 86400)} d ago`
}

// "catalog 7, rules 2" (kinds in name order), or an em dash.
export function versionsText(v) {
  const keys = Object.keys(v || {}).sort()
  return keys.length ? keys.map(k => `${k} ${v[k]}`).join(', ') : '—'
}

export function keyFpText(fps) {
  const keys = Object.keys(fps || {}).sort()
  return keys.length ? keys.map(k => `${keyLabel(k)} ${fps[k]}`).join(' · ') : '—'
}

export function mismatchText(r) {
  const m = (r && r.key_mismatch) || []
  return m.length ? `Differs from the oldest live replica: ${m.map(keyLabel).join(', ')}` : ''
}

export function replicaRows(data) {
  return ((data && data.replicas) || []).map(r => ({
    ...r,
    short: String(r.replica_id || '').slice(0, 14),
    state: replicaState(r),
    badge: stateBadge(r),
    versions: versionsText(r.snapshot_versions),
    keys: keyFpText(r.key_fps),
    mismatch: mismatchText(r),
  }))
}

// The one line above the table.
export function summary(data) {
  const rows = (data && data.replicas) || []
  if (!rows.length) return 'No replica has reported yet.'
  const live = rows.filter(r => r.live)
  const notReady = live.filter(r => !r.ready).length
  const differ = live.filter(r => r.key_mismatch && r.key_mismatch.length).length
  const parts = [`${live.length} live of ${rows.length} listed`]
  if (notReady) parts.push(`${notReady} not ready`)
  if (differ) parts.push(`${differ} with differing keys`)
  return parts.join(', ') + '.'
}

export const NOTE = 'A replica is live while its heartbeat is under 5 seconds old, and listed for a day after its last one. '
  + "A replica whose keys differ from the oldest live replica's refuses proxied requests (503 replica_misconfigured) "
  + 'unless CC_ALLOW_KEY_MISMATCH=1. A replica that has not confirmed its first shared tick answers 503 replica_not_ready; '
  + 'it clears by itself in a second or two, and if it stays, check the database link.'
