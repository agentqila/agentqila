// Debug setup page (route /debug/setup): the words, the commands and the state reading. Pure, so node --test covers them.
// Facts checked against: proxy/cc_proxy.py (_start_debug, _debug_status, _handle_debug, _handle_shutdown),
// python/context_compiler/debug_mode.py (settings_from_env, default_checkpoint_dir, DebugMode), docs/security.md (privileges),
// docs/superpowers/specs/2026-10-31-debug-mode-design.md. The commands are the same ones docs/debugging.md lists.

export const SETUP_PATH = '/debug/setup'
export const POLL_MS = 30000

export const PRIVILEGES = [
  { id: 'run.debug.list', needs: 'read', text: 'See which requests are held and which breakpoints exist (no message text).' },
  { id: 'run.debug.list_content', needs: 'content', text: 'Also see the text of a held request, when content capture is on.' },
  { id: 'run.debug.control', needs: 'admin (manage)', text: 'Continue, step, reject or stop a held request, and add, change or remove breakpoints.' },
]

export const RISKS = [
  'A held request keeps the agent waiting. The client connection stays open until you act or the timer ends.',
  'While debug mode is on, any matching request from any agent of the install can be held, not only yours.',
  'The default for a timeout is to reject the request: the agent gets an error and a long unattended run can fail.',
  'A stop checkpoint writes a sealed file to disk (facts only, never message text).',
]
export const WARNING = 'Use debug mode on a development workspace. Never leave it on in production: it can hold live traffic.'

export const ENV_VARS = [
  { name: 'CC_PROXY_DEBUG', value: '1', note: 'Switches debug mode on when the proxy starts, and then decides: the console switch above is locked while it is set. Leave it unset to switch from the console.', required: false },
  { name: 'CC_PROXY_DEBUG_TIMEOUT_S', value: '120', note: 'Seconds a request is held before the timeout rule applies (default 120).' },
  { name: 'CC_PROXY_DEBUG_ON_TIMEOUT', value: 'reject', note: 'What happens at the timeout: reject (default, the agent gets a refusal) or release (the request goes on to the provider).' },
  { name: 'CC_PROXY_DEBUG_MAX_PAUSED', value: '8', note: 'Most requests held at once (default 8). More are refused, not queued.' },
  { name: 'CC_PROXY_DEBUG_CHECKPOINT_DIR', value: '', note: 'Where stop checkpoints are written. Default: .context-compiler/debug-checkpoints in your home folder.' },
]

export const PROXY_URL = 'http://127.0.0.1:8760'

/** Start commands per shell. `dir` (optional) is added as the checkpoint folder. */
export function startCommand(shell, { timeout = '120', onTimeout = 'reject', maxPaused = '8', dir = '' } = {}) {
  const t = String(timeout || '120'); const o = onTimeout === 'release' ? 'release' : 'reject'; const m = String(maxPaused || '8')
  if (shell === 'powershell') {
    return ['$env:CC_PROXY_DEBUG = "1"', `$env:CC_PROXY_DEBUG_TIMEOUT_S = "${t}"`, `$env:CC_PROXY_DEBUG_ON_TIMEOUT = "${o}"`, `$env:CC_PROXY_DEBUG_MAX_PAUSED = "${m}"`,
      ...(dir ? [`$env:CC_PROXY_DEBUG_CHECKPOINT_DIR = "${dir}"`] : []), 'python proxy/cc_proxy.py'].join('\n')
  }
  return ['export CC_PROXY_DEBUG=1', `export CC_PROXY_DEBUG_TIMEOUT_S=${t}`, `export CC_PROXY_DEBUG_ON_TIMEOUT=${o}`, `export CC_PROXY_DEBUG_MAX_PAUSED=${m}`,
    ...(dir ? [`export CC_PROXY_DEBUG_CHECKPOINT_DIR="${dir}"`] : []), 'python proxy/cc_proxy.py'].join('\n')
}

export const SHUTDOWN = {
  powershell: `Invoke-RestMethod "${PROXY_URL}/__cc_shutdown?force=1"`,
  bash: `curl "${PROXY_URL}/__cc_shutdown?force=1"`,
}
export const STATUS_CHECK = {
  powershell: `(Invoke-RestMethod "${PROXY_URL}/__cc_status").debug | ConvertTo-Json`,
  bash: `curl -s ${PROXY_URL}/__cc_status | python -c "import sys,json; print(json.load(sys.stdin)['debug'])"`,
}
/** A test request that a breakpoint will hold. The model name and key are yours. */
export const TEST_REQUEST = {
  powershell: ['$body = \'{"model":"YOUR_MODEL","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}\'',
    `Invoke-RestMethod "${PROXY_URL}/v1/messages" -Method Post -ContentType "application/json" -Headers @{ "x-api-key" = $env:ANTHROPIC_API_KEY; "anthropic-version" = "2023-06-01" } -Body $body`].join('\n'),
  bash: [`curl ${PROXY_URL}/v1/messages \\`, '  -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01" -H "content-type: application/json" \\',
    '  -d \'{"model":"YOUR_MODEL","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}\''].join('\n'),
}
export const DASHBOARD_NOTE = 'The dashboard asks the proxy whether debug mode is on, so it does not need CC_PROXY_DEBUG itself. Only when the proxy does not answer does it fall back to its own CC_PROXY_DEBUG setting.'

export const ACTIONS = [
  { name: 'Continue', text: 'Releases the held request to the provider as it is. The next matching request is held again.' },
  { name: 'Step', text: 'Releases it and arms the same session: its next request is held too, so you advance one request at a time.' },
  { name: 'Reject', text: 'Refuses it. The agent gets an error and nothing is sent to the provider.' },
  { name: 'Stop with checkpoint', text: 'Refuses it, keeps the session stopped (every later request is refused) and writes a sealed checkpoint file: facts about the session (run, agent, model, turn, cost estimate, which breakpoint, who stopped it), never message text. The audit row names its id.' },
]
export const RELEASE_RULES = [
  'Timeout: when the hold timer ends the request is rejected, or released if CC_PROXY_DEBUG_ON_TIMEOUT=release.',
  'Switching off from the console (or its timer): nothing new is held; a request already held still ends by its own timer or your decision.',
  'Restarting the proxy without CC_PROXY_DEBUG=1 drops every held connection; the agents see a closed connection and retry on their own terms. Continue or reject what you can before you restart.',
  'Limit: with CC_PROXY_DEBUG_MAX_PAUSED requests already held, the next one is refused with a limit error, not queued.',
]

export const COMPARE = [
  { aspect: 'What it does', debug: 'Holds a live model request before it leaves the proxy, until a person acts.', debugger: 'Watches requests for a condition (for example a cost above a number) and raises a breakpoint packet.' },
  { aspect: 'Page', debug: 'Debug (this setup page explains how to switch it on)', debugger: 'Debugger' },
  { aspect: 'Needs a restart', debug: 'No when switched from the console (organisation admin); yes when set with CC_PROXY_DEBUG=1', debugger: 'No' },
  { aspect: 'Effect on traffic', debug: 'The agent waits; it can be rejected or stopped', debugger: 'Observes by condition; production and development modes' },
  { aspect: 'Who may use it', debug: 'run.debug.list / list_content / control', debugger: 'Set by the Debugger page and its /api/breakpoints routes, not by these privileges' },
]

/** State of the setup page from the GET /api/debug/setup answer (null while loading). ->
 *  {key: 'loading'|'on'|'off'|'requested_failed'|'no_core'|'unknown', label, tone, detail} */
export function setupState(resp) {
  if (!resp) return { key: 'loading', label: 'Checking', tone: 'plain', detail: 'Reading the proxy status.' }
  if (!resp.reachable || !resp.debug) {
    return { key: 'unknown', label: 'Unknown', tone: 'warn', detail: resp && resp.reachable ? 'The proxy answered, but it is older than this page and does not report a debug state. Start it again from this version.' : 'The proxy did not answer on its status address, so its debug state is unknown. Start the proxy first (it must run on the same machine as the dashboard).' }
  }
  const d = resp.debug
  if (d.enabled) return { key: 'on', label: 'On', tone: 'danger', detail: 'Debug mode is on: matching requests are held.' }
  if (d.requested) return { key: 'requested_failed', label: 'Asked for, not running', tone: 'warn', detail: d.available === false ? 'Debug mode was asked for but this build has no debug mode. Rebuild the core.' : 'Debug mode was asked for (CC_PROXY_DEBUG or the switch above) but the proxy could not start it (it needs the database for the identity and audit trail). Read the proxy log line "debug mode not started".' }
  if (d.available === false) return { key: 'no_core', label: 'Off, unavailable', tone: 'warn', detail: 'This build has no debug mode. Rebuild the core, then restart the proxy.' }
  return { key: 'off', label: 'Off', tone: 'plain', detail: 'Nothing is held. An organisation admin can switch debug mode on above, or start the proxy with CC_PROXY_DEBUG=1.' }
}

/** Settings rows for the state card. */
export function settingsRows(resp) {
  const d = resp && resp.debug
  if (!d || !d.enabled) return []
  const secs = v => (typeof v === 'number' ? `${v} s` : 'not reported')
  return [
    ['Requests held now', typeof d.held === 'number' ? String(d.held) : 'not reported'],
    ['Hold timer', secs(d.timeout_s)],
    ['At the timer', d.on_timeout === 'release' ? 'release the request' : d.on_timeout === 'reject' ? 'reject the request' : 'not reported'],
    ['Most held at once', typeof d.max_paused === 'number' ? String(d.max_paused) : 'not reported'],
    ['Checkpoint folder', (d.checkpoint_dir_custom ? 'set by CC_PROXY_DEBUG_CHECKPOINT_DIR' : 'default (home folder)') + (d.checkpoint_dir_writable === true ? ', writable' : d.checkpoint_dir_writable === false ? ', NOT writable: a stop cannot save its checkpoint' : '')],
  ]
}

/** The one case where the dashboard cannot know the state: the proxy did not answer, so it falls back to its own
 *  CC_PROXY_DEBUG setting for forwarding /v1/debug. '' when the proxy answered. */
export function unknownNote(resp) {
  if (!resp || resp.reachable) return ''
  return `The proxy did not answer, so the real debug state is unknown. Until it does, this dashboard treats debug mode as ${resp.dashboard_forwards ? 'on' : 'off'} because of its own CC_PROXY_DEBUG setting.`
}

/** Debug mode on/off from the Data sources answer (GET /api/sources, the same data as the header chip):
 *  true / false, or null while unread or when the proxy status is unknown. One poller feeds the chip, the banner and the menu. */
export function debugOnFrom(sources) {
  const d = sources && Array.isArray(sources.sources) ? sources.sources.find(s => s.id === 'debug') : null
  if (!d || d.state === 'not_configured') return null
  return d.state === 'ok'
}

/** The banner every page shows while the proxy reports debug on, from the sources data. null when off, unknown or unread. */
export function bannerFor(sources) {
  if (debugOnFrom(sources) !== true) return null
  const d = sources.sources.find(s => s.id === 'debug')
  const h = d.detail && d.detail.held
  const held = typeof h === 'number' ? h : null
  return { title: 'Debug mode is ON', text: held ? `${held} request${held === 1 ? ' is' : 's are'} held right now. Agents are waiting.` : 'Requests that match a breakpoint are held and the agent waits for you. Do not leave this on in production.', held, to: '/debug', setup: SETUP_PATH }
}

export const DEBUG_SETUP_LINK = { to: SETUP_PATH, label: 'Debug setup' }
