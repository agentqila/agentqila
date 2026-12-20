// "Connect your first agent" (pure, node --test): which of the four steps are done, and the plain words for a key check and
// a test request. Decides nothing the server has not said: keys come from GET /api/connect/provider-keys (or {forbidden: true}
// on a 403), tokens from GET /api/w/<ws>/tokens, lastSeen from GET /api/connect/last-seen.
import { forbiddenWords } from './errorWords.js'

export const STEP_IDS = ['provider', 'token', 'connect', 'test']
export const STEP_TITLES = { provider: 'Provider key', token: 'Workspace token', connect: 'Connect your agent', test: 'Test it' }
// The first-run wizard for an administrator starts with two confirm steps (the mode and the adopters `aq quickstart` chose). Both are
// skippable and never block; the four steps above keep their ids, order and states.
export const SETUP_STEP_IDS = ['mode', 'adopters']
export const WIZARD_STEP_IDS = [...SETUP_STEP_IDS, ...STEP_IDS]
export const WIZARD_STEP_TITLES = { mode: 'Mode', adopters: 'Adopters', ...STEP_TITLES }

/** The step ids the wizard shows: with the setup steps only when the page could read them (an administrator). */
export const wizardIds = withSetup => (withSetup ? WIZARD_STEP_IDS : STEP_IDS)

/** The states of the wizard's steps: the setup steps are `done` once confirmed, else `todo` (never blocked); the rest as stepStates. */
export function wizardStates(input = {}, confirmed = {}, withSetup = false) {
  const base = stepStates(input)
  if (!withSetup) return base
  return [...SETUP_STEP_IDS.map(id => ({ id, state: confirmed[id] ? 'done' : 'todo', why: id === 'mode' ? 'Confirm how applications are governed.' : 'Confirm which agents and frameworks to wire.' })), ...base]
}

export const FORBIDDEN_WHY = 'Needs configuration access.'

const arr = x => (Array.isArray(x) ? x : [])
const live = t => t && !t.revoked_at && t.status !== 'revoked' && t.status !== 'expired'

/** [{id, state: 'done'|'todo'|'blocked', why}] in the fixed order provider, token, connect, test. */
export function stepStates({ keys, tokens, lastSeen } = {}) {
  if (keys && keys.forbidden) return STEP_IDS.map(id => ({ id, state: 'blocked', why: forbiddenWords(keys.code, FORBIDDEN_WHY) }))
  const fams = arr(keys && keys.families)
  const inUse = fams.find(f => f.set || (f.source_in_use && f.source_in_use !== 'none'))
  const provider = inUse
    ? { state: 'done', why: inUse.set ? `A ${inUse.label || inUse.family} key is saved.` : `The install's own ${inUse.label || inUse.family} key is in use.` }
    : keys && keys.can_store === false
      ? { state: 'blocked', why: 'This install cannot save a key yet.' }
      : { state: 'todo', why: 'Paste the key your provider gave you.' }
  const has = arr(tokens).some(live)
  const token = has ? { state: 'done', why: 'You have a workspace token.' } : { state: 'todo', why: 'Create a token your agent signs in with.' }
  const latest = lastSeen && (lastSeen.latest || lastSeen.first_after)
  const seen = !!latest || Number(lastSeen && lastSeen.count) > 0
  const connect = seen ? { state: 'done', why: 'A request from your agent has arrived.' } : { state: 'todo', why: 'Copy the settings into your agent.' }
  const s = latest ? Number(latest.status) : 0
  const test = s >= 200 && s < 300
    ? { state: 'done', why: 'Your agent got an answer through the proxy.' }
    : { state: 'todo', why: seen ? 'A request arrived but did not get an answer yet.' : 'Send one request and watch it arrive.' }
  return [{ id: 'provider', ...provider }, { id: 'token', ...token }, { id: 'connect', ...connect }, { id: 'test', ...test }]
}

/** The first step still to do (blocked steps are skipped), or null. */
export function nextStep(states) {
  const s = arr(states).find(x => x.state === 'todo')
  return s ? s.id : null
}

const CHECK = {
  valid: { tone: 'ok', lead: 'The provider accepted this key.' },
  rejected: { tone: 'warn', lead: 'The provider did not accept this key.' },
  rate_limited: { tone: 'warn', lead: 'The provider is busy and asked us to slow down, so the key could not be checked just now.' },
  unreachable: { tone: 'warn', lead: 'The provider could not be reached from here, so the key was not checked.' },
  unknown: { tone: 'info', lead: 'The check gave no clear answer.' },
}

/** The words for a key check answer: {tone, text}. The server's own message follows the lead sentence. */
export function checkMessage(r) {
  const c = CHECK[r && r.state] || CHECK.unknown
  const m = String((r && r.message) || '').trim()
  const h = String((r && r.host) || '').trim()
  const text = m ? `${c.lead} ${m}` : c.lead
  return { tone: c.tone, text: h ? `${text} Checked against ${h}.` : text }
}

const KEY_CODES = new Set(['authentication_error', 'invalid_api_key', 'permission_error', 'invalid_request_error_api_key', 'no_provider_key'])

/** A test request answer as {kind, text, next, step}: what happened and which step to go back to. */
export function testOutcome(r) {
  if (!r) return null
  if (r.ok) return { kind: 'ok', text: `The proxy answered in ${r.ms ?? '?'} ms.`, next: '', step: null }
  const status = Number(r.status) || 0
  const code = String(r.code || '')
  if (status === 0 || code === 'unreachable') return { kind: 'proxy_unreachable', text: 'The proxy could not be reached.', next: 'Check that the proxy is running, then try again.', step: 'connect' }
  if (status === 404) return { kind: 'address_wrong', text: 'The proxy did not know that address.', next: 'Check the address in your agent settings.', step: 'connect' }
  if (KEY_CODES.has(code)) return { kind: 'key_rejected', text: 'The provider refused the provider key.', next: 'Go back to step 1 and paste a working provider key.', step: 'provider' }
  if (status === 401 || status === 403) return { kind: 'token_rejected', text: 'The proxy refused the workspace token.', next: 'Go back to step 2 and create a new token.', step: 'token' }
  return { kind: 'other', text: `The test did not succeed (status ${status}).`, next: 'Open the Runs page to see the reason.', step: null }
}

const SAVE_REASON = {
  no_database: { text: 'This install has no database it can save to. Ask an administrator to finish setup.' },
  audit_failed: { text: 'The key was not saved because the record of the change could not be written. Try again; if it keeps failing, ask an administrator.' },
  store_failed: { text: 'The key was not saved because the record of the change could not be written. Try again; if it keeps failing, ask an administrator.' },
  encryption_key_missing: { text: 'This install has no unlock key for saved keys yet, so the key was not saved. Ask an administrator to set up the unlock key.',
    tech: "Set CC_ENCRYPTION_KEY (64 hex characters) in the dashboard's and the proxy's environment, then restart them." },
  bad_body: { text: 'The key could not be sent. Reload the page and try again.' },
}

/** The words for a failed save, check or remove: {text, tech?}, mapped by the server's `reason` (provider_keys_api.py). Only a
 * 422 keeps the server's sentence: it is one of the fixed Rust normalize_key reasons, which never contain the input. */
export function saveFailWords(status, body, fallback = 'The key was not saved. Try again; if it keeps failing, ask an administrator.') {
  const reason = body && body.reason
  if (body && body.error === 'install_admin_required') return { text: forbiddenWords(body.error, fallback) }
  if (SAVE_REASON[reason]) return SAVE_REASON[reason]
  if (status === 409) return SAVE_REASON.encryption_key_missing
  if (status === 422 && body && typeof body.error === 'string' && body.error) return { text: body.error }
  if (status === 404 && body && body.reason === 'no_key') return { text: body.error }
  return { text: fallback }
}

/** What a provider change resets: the typed key (an Anthropic key must not be saved under OpenAI) and the last check. */
export const FAMILY_CHANGE_RESET = { keyText: '', check: null }

/** Each proxy's mode (CC_PROXY_STORED_KEYS on that proxy) in plain words. */
export const MODE_WORDS = { auto: 'uses pasted keys only when it has no key of its own', on: 'prefers pasted keys', off: 'ignores pasted keys' }

const canUse = p => {
  if (!p || !MODE_WORDS[p.mode]) return 'unknown'
  if (p.mode === 'off') return 'no'
  if (p.readable === false || Object.values(p.families || {}).includes('unreadable')) return 'no'
  return p.readable === true ? 'yes' : 'unknown' // readable null or missing: not known
}

/** A proxy's in-use word for `family` from the server (`in_use`, the Rust rule over its mode, stored state and own key), or
 * 'unknown' when the proxy did not say (an older proxy publishes no own_keys). */
export const proxyInUse = (p, family) => {
  const w = p && p.in_use && family ? p.in_use[family] : null
  return ['stored', 'env', 'none', 'row'].includes(w) ? w : 'unknown'
}

const USES = { stored: 'uses the pasted key', env: 'keeps its own key', row: 'keeps its own key', none: 'has no key yet' }

/** [{id, text, tone}] for GET /api/connect/provider-keys `proxies`: the mode words, "can use them: yes/no/unknown" and, for
 * `family` when the proxy said, which key it uses. A proxy in mode off is info, not a warning: it chose not to read pasted keys. */
export function proxyLines(proxies, family) {
  return arr(proxies).map(p => {
    const can = canUse(p)
    const words = MODE_WORDS[p && p.mode] || 'mode not known'
    const tone = p && p.mode === 'off' ? 'info' : can === 'yes' ? 'ok' : can === 'no' ? 'warn' : 'info'
    const uses = family ? USES[proxyInUse(p, family)] : null
    const tail = p && p.fallback ? '; the other proxies are not reporting' : ''
    return { id: String((p && p.replica) || '?'), text: `${words}; can use them: ${can}${uses ? `; ${uses}` : ''}${tail}`, tone }
  })
}

const IN_USE_WORDS = { stored: 'pasted key', env: "the proxy's own key", row: "the proxy's own key", none: 'no key yet' }
const DASH_WORDS = { stored: 'pasted key', env: "the install's own key", none: 'no key yet' }
const CAUTIOUS = 'pasted key, unless the proxy has its own key'

/** The "In use" words for the family `cur` ({family, set, source_in_use}) over the proxies the server listed. With one proxy,
 * that proxy's own answer; with several, the shared answer when they agree, else "depends on the proxy (see the list)". A
 * proxy that did not say (older proxy) never gets "pasted key" unless it prefers pasted keys: the cautious wording instead. */
export function inUseWords(cur, proxies) {
  if (!cur) return DASH_WORDS.none
  const ps = arr(proxies)
  const one = p => {
    const w = proxyInUse(p, cur.family)
    if (w !== 'unknown') return IN_USE_WORDS[w]
    if (!cur.set) return DASH_WORDS[cur.source_in_use] || DASH_WORDS.none
    return p && p.mode === 'on' && canUse(p) === 'yes' ? IN_USE_WORDS.stored : CAUTIOUS
  }
  if (!ps.length) {
    if (cur.set && cur.source_in_use === 'stored') return CAUTIOUS
    return DASH_WORDS[cur.source_in_use] || DASH_WORDS.none
  }
  const words = [...new Set(ps.map(one))]
  return words.length === 1 ? words[0] : 'depends on the proxy (see the list below)'
}

const PREFER_TECH = "Set CC_PROXY_STORED_KEYS=on in that proxy's environment and restart it (auto, the default, uses a pasted key only when the proxy has no key of its own; off never reads pasted keys)."

/** The one mode note under "In use" once a key is saved: {text, tech} or null; each single-proxy note is one sentence and
 * agrees with inUseWords. Variable names only in `tech` (the Technical details disclosure). */
export function modeNote(proxies, family) {
  const ps = arr(proxies)
  if (!ps.length) return null
  if (ps.length === 1) {
    const m = ps[0].mode
    const w = proxyInUse(ps[0], family)
    if (m === 'on') return { text: 'This proxy prefers pasted keys, so it uses the saved key even if it has a key of its own.' }
    if (m === 'off') return { text: 'This proxy ignores pasted keys and uses only its own key; to use the saved key, ask whoever runs the proxy to switch it to prefer pasted keys.', tech: PREFER_TECH }
    if (w === 'env' || w === 'row') return { text: 'This proxy keeps using its own key and uses a pasted key only when it has none; to use the saved key instead, ask whoever runs the proxy to switch it to prefer pasted keys.', tech: PREFER_TECH }
    if (w === 'stored') return { text: 'This proxy has no key of its own for this provider, so it uses the saved key.' }
    return { text: 'This proxy uses a pasted key only when it has no key of its own; to use the saved key even then, ask whoever runs the proxy to switch it to prefer pasted keys.', tech: PREFER_TECH }
  }
  if (!ps.some(p => p.mode !== 'on')) return null
  return { text: 'Where a proxy uses pasted keys only when it has none, it keeps using its own key if it already has one; a proxy that ignores pasted keys never uses the saved one. To change that, ask whoever runs the proxy to switch it to prefer pasted keys.', tech: PREFER_TECH }
}

/** Step 4: which proxy served the request. Named only when the answer carries a replica id; with several proxies and no id,
 * "a proxy"; with one proxy, nothing to add (null). */
export function servedBy(got, proxies) {
  const r = got && typeof got.replica === 'string' && got.replica ? got.replica : null
  if (r) return `It went through proxy ${r}.`
  return arr(proxies).length > 1 ? 'It went through a proxy; this page cannot tell which one.' : null
}
