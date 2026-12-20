// The Debug setup page's switch (PUT /api/debug/setup/switch). Pure words and request building; every rule (the typed word, the
// minute choices, the ranges, who may switch, whether the environment wins) is the server's, decided in Rust. The limits shown
// here come from the GET /api/debug/setup `switch.limits` answer, never from a copy in this file.

export const SWITCH_URL = '/api/debug/setup/switch'
export const ADMIN_ONLY = 'Only an organisation admin can switch debug mode. Every switch is written to the audit log.'
export const WHY_TEXT = 'Debug mode holds live model requests, so the switch is deliberately narrow: organisation admin only, a typed word to turn it on, an automatic off timer, and an audit row for every change. The proxy picks the change up within seconds, with no restart. If CC_PROXY_DEBUG is set in the proxy\'s environment, that decides and this switch is locked.'
export const OFF_HELP = 'Turning it off stops new requests being held. A request already held still ends by its own timer or a decision on the Debug page.'

const pad = n => String(n).padStart(2, '0')

/** "14:05" local time from epoch seconds, '' when not a number. */
export function clock(epochS) {
  if (typeof epochS !== 'number' || !Number.isFinite(epochS)) return ''
  const d = new Date(epochS * 1000)
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** Minutes left until `until` (epoch s), at least 0, or null. */
export function minutesLeft(until, nowMs = Date.now()) {
  if (typeof until !== 'number' || !Number.isFinite(until)) return null
  return Math.max(0, Math.ceil((until * 1000 - nowMs) / 60000))
}

/** {key, label, tone, detail, canSwitch} for the card. `sw` is the `switch` block of GET /api/debug/setup (may be missing on an older server). */
export function switchState(sw, nowMs = Date.now()) {
  if (!sw) return { key: 'unknown', label: 'Unknown', tone: 'plain', detail: 'The server did not report the switch (it is older than this page).', canSwitch: false }
  if (sw.locked) return { key: 'locked', label: 'Locked', tone: 'warn', detail: sw.locked_reason || 'CC_PROXY_DEBUG is set in the environment, so it decides.', canSwitch: false }
  if (sw.available === false) return { key: 'unavailable', label: 'Unavailable', tone: 'warn', detail: sw.reason || 'The switch is not available here.', canSwitch: false }
  if (sw.state === 'on') {
    const left = minutesLeft(sw.until, nowMs)
    const by = sw.by ? ` by ${sw.by}` : ''
    return { key: 'on', label: 'On', tone: 'danger', detail: `Switched on${by}. It turns itself off at ${clock(sw.until)}${left != null ? ` (${left} min left)` : ''}.`, canSwitch: true }
  }
  if (sw.state === 'expired') return { key: 'expired', label: 'Off (timed out)', tone: 'plain', detail: `It turned itself off${sw.until ? ` at ${clock(sw.until)}` : ''}.`, canSwitch: true }
  return { key: 'off', label: 'Off', tone: 'plain', detail: 'Nothing is held. An admin can turn it on here for a limited time.', canSwitch: true }
}

/** The PUT body to turn on. Numbers stay numbers; an empty field is left out so the server's default applies. */
export function onBody({ confirm, minutes, timeout, onTimeout, maxPaused }) {
  const b = { enabled: true, confirm: String(confirm || '') }
  if (minutes !== '' && minutes != null) b.minutes = Number(minutes)
  if (timeout !== '' && timeout != null) b.timeout_s = Number(timeout)
  if (onTimeout) b.on_timeout = onTimeout
  if (maxPaused !== '' && maxPaused != null) b.max_paused = Number(maxPaused)
  return b
}

export const OFF_BODY = { enabled: false }

/** The typed word matches (the button only; the server checks again). */
export const confirmed = (typed, sw) => String(typed || '') === String((sw && sw.limits && sw.limits.confirm) || 'DEBUG')

/** Option label for the automatic-off dropdown. */
export const minutesLabel = m => (m % 60 === 0 ? `${m / 60} hour${m === 60 ? '' : 's'}` : `${m} minutes`)

/** Send the switch. -> {error, body}. */
export async function sendSwitch(fetchFn, body) {
  try {
    const r = await fetchFn(SWITCH_URL, { keepSession: true, method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    const j = await r.json().catch(() => ({}))
    if (!r.ok) return { error: j.error || j.reason || `Refused (HTTP ${r.status})` }
    return { error: '', body: j }
  } catch (_) { return { error: 'Could not reach the server.' } }
}
