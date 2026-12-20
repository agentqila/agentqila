// Shared vocabulary for "how far can this figure or state be trusted". Pure (node --test); the components only draw it.
// Measured: read from the source just now. Estimated: the product's own estimate. Partial: only some of it was read.
// Stale: the last answer is older than it should be (or a refresh failed). Unavailable: nothing could be read.
// Not permitted: the signed-in role may not read it. Unknown is never healthy: only Measured and Estimated can be.

export const STATES = ['Measured', 'Estimated', 'Partial', 'Stale', 'Unavailable', 'Not permitted', 'Not applicable']

const TABLE = {
  'Not applicable': { tone: 'unknown', cls: 'border-white/15 text-gray-400', aria: 'not applicable to this deployment', healthy: false },
  Measured: { tone: 'ok', cls: 'border-emerald-400/30 text-emerald-300', aria: 'measured: read from its source', healthy: true },
  Estimated: { tone: 'estimate', cls: 'border-sky-400/30 text-sky-300', aria: 'estimated, not measured', healthy: true },
  Partial: { tone: 'warn', cls: 'border-amber-400/40 text-amber-300', aria: 'partial: only some of it could be read', healthy: false },
  Stale: { tone: 'warn', cls: 'border-amber-400/40 text-amber-300', aria: 'stale: older than it should be', healthy: false },
  Unavailable: { tone: 'unknown', cls: 'border-white/15 text-gray-400', aria: 'unavailable: it could not be read', healthy: false },
  'Not permitted': { tone: 'unknown', cls: 'border-white/15 text-gray-400', aria: 'not permitted: your role may not read it', healthy: false },
}

/** The vocabulary entry of a state name; an unknown name reads as Unavailable (never guessed healthy). */
export function stateInfo(state) {
  const name = Object.prototype.hasOwnProperty.call(TABLE, state) ? state : 'Unavailable'
  return { id: name, label: name, ...TABLE[name] }
}

export const stateLabel = (state) => stateInfo(state).label
export const stateTone = (state) => stateInfo(state).tone
/** "Proxy: stale: older than it should be" for screen readers. */
export const stateAria = (state, name) => (name ? `${name}: ${stateInfo(state).aria}` : stateInfo(state).aria)

/** True only for a state that reads as all clear (Measured, Estimated). Missing, stale, partial, unavailable and not
    permitted data is never healthy. */
export const isHealthy = (state) => stateInfo(state).healthy === true

/** True when a source could not be checked: anything but Measured / Estimated. */
export const isUnchecked = (state) => !isHealthy(state)

/** The least trustworthy of several states (Unavailable < Not permitted < Stale < Partial < Estimated < Measured in
    trust, so the worst is returned); [] reads as Unavailable. */
const ORDER = ['Unavailable', 'Not permitted', 'Not applicable', 'Stale', 'Partial', 'Estimated', 'Measured']
export function worstState(states) {
  const list = (Array.isArray(states) ? states : []).map((s) => stateInfo(s).id)
  if (!list.length) return 'Unavailable'
  return list.reduce((a, b) => (ORDER.indexOf(b) < ORDER.indexOf(a) ? b : a))
}

/** Age in seconds -> Measured (fresh enough), Stale (older than staleAfterS), Unavailable (no age). */
export function stateFromAge(ageS, staleAfterS) {
  if (typeof ageS !== 'number' || !Number.isFinite(ageS)) return 'Unavailable'
  return ageS > staleAfterS ? 'Stale' : 'Measured'
}

// ---- the live-event connection (a WebSocket / event stream to this page: NOT platform health) -----------------------
export const LIVE_TOOLTIP = 'The live event stream to this page; proxy, enforcement and recording health are separate'

/** 'connected' | 'reconnecting' | 'disconnected': reconnecting only when the stream was up before and dropped. */
export function liveState(connected, everConnected = false) {
  if (connected) return 'connected'
  return everConnected ? 'reconnecting' : 'disconnected'
}
/** 'Live updates: connected' (never 'Offline' alone). */
export const liveLabel = (connected, everConnected = false) => `Live updates: ${liveState(connected, everConnected)}`
export const LIVE_DOT = { connected: 'bg-emerald-400', reconnecting: 'bg-amber-400', disconnected: 'bg-red-400' }

// ---- a source that decides whether a screen may say "all clear" ---------------------------------------------------
/** Sources that could not be checked: [{name, state}] -> those that are not Measured/Estimated and not still loading.
    A source in state 'loading' is "still checking", reported separately by checkingSources. */
export const failedSources = (sources) => (Array.isArray(sources) ? sources : []).filter((s) => s && s.state !== 'loading' && isUnchecked(s.state))
export const checkingSources = (sources) => (Array.isArray(sources) ? sources : []).filter((s) => s && s.state === 'loading')

/** "Could not check: approvals (unavailable), guard (not permitted)"; '' when every source was read. */
export function couldNotCheckText(sources) {
  const f = failedSources(sources)
  return f.length ? `Could not check: ${f.map((s) => `${s.name} (${stateInfo(s.state).label.toLowerCase()})`).join(', ')}` : ''
}

/** May a list say "No action needed."? Only when it is empty and every source was read (none failed, none still loading). */
export const mayClaimAllClear = (sources) => failedSources(sources).length === 0 && checkingSources(sources).length === 0
