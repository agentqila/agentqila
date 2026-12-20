// ONE translation from what a server or the browser reports to a sentence a person can act on: what happened, and what to do.
// fetchJson (runsShared.js), errText, the toasts and the error boundary all read it, so a code is worded once.
//   - a server error CODE (snake_case, "temporarily_unavailable") -> the sentence below, with the code kept in brackets for support;
//   - a code that is not listed -> a generic sentence plus the code;
//   - a server SENTENCE ("invalid run id") -> kept as the server wrote it;
//   - a bare HTTP status, or the browser's own network failure -> a sentence about it;
//   - raw JavaScript error text (TypeError, "Cannot read properties of undefined", a stack) -> NEVER shown: one generic sentence.
import { REFUSAL_WORDS } from './workspaceMode.js'

const TRY = 'Try again; if it keeps happening run "aq doctor".'

export const ERROR_WORDS = {
  // availability
  unavailable: `This part of the server is not available right now. ${TRY}`,
  temporarily_unavailable: `The server could not answer just now. ${TRY}`,
  engine_unavailable: `The core engine is not loaded. Restart the dashboard, then ${TRY.toLowerCase()}`,
  engine_error: `The core engine could not complete this. ${TRY}`,
  core_unavailable: `The core engine is not loaded. Restart the dashboard, then ${TRY.toLowerCase()}`,
  stale_core: 'The core engine is older than this dashboard. Restart the dashboard so both are the same version.',
  dashboards_unavailable: `Dashboards could not be read. ${TRY}`,
  attribution_unavailable: 'The agent behind this request could not be identified. Check the token or the client name the agent sends.',
  application_unavailable: 'The application for this request is not available. Check it is registered under Admin console, Applications.',
  provider_key_missing: 'No provider key is set for this request. Add one under Admin console, Model connections.',
  gateway_not_configured: 'The gateway is not set up. Configure it under Admin console, Gateways.',
  a2a_not_configured: 'Agent-to-agent calls are not set up on this install.',
  not_configured: 'This is not set up yet. An admin can configure it in the Admin console.',
  federation_unavailable: 'Cross-organization sharing is not available on this install.',
  federation_shared_only: 'Cross-organization sharing needs a shared (multi-user) install.',
  a2a_gateway_shared_only: 'The agent-to-agent gateway needs a shared (multi-user) install.',
  peer_unavailable: 'The other organization could not be reached. Try again later.',
  target_unavailable: 'The target could not be reached. Check that it is running, then try again.',
  workflow_storage_unavailable: `Workflow storage is not available. ${TRY}`,
  assurance_storage_unavailable: `Assurance storage is not available. ${TRY}`,
  mfa_unavailable: 'Two-step sign-in is not available on this install.',
  // access
  forbidden: 'Your role does not allow this. Ask an admin for access.',
  account_only: 'Only the administrator of this install may do this.',
  org_scope_needs_org_admin: 'This needs an organization administrator. Ask one to do it or to grant you the role.',
  workflow_permission_required: 'You need the workflow permission for this. Ask an admin.',
  workflow_config_permission_required: 'You need the configuration permission for this. Ask an admin.',
  assurance_permission_required: 'You need the assurance permission for this. Ask an admin.',
  workspace_not_in_scope: 'That workspace is outside what you can see. Switch workspace, or ask an admin.',
  origin_not_allowed: 'This page was opened from an address the server does not accept. Open the dashboard at its own address.',
  revoked: 'This access was revoked. Sign in again or ask an admin for a new one.',
  no_account: 'There is no account for this sign-in. Ask an admin to create one.',
  current_password_wrong: 'The current password is not right. Check it and try again.',
  weak_password: 'That password is too weak. Use a longer one with a mix of characters.',
  invalid_otp: 'That one-time code is not right or has expired. Request a new one.',
  already_enrolled: 'Two-step sign-in is already set up for this account.',
  // not found / state
  not_found: 'That could not be found. It may have been removed; refresh the page.',
  application_not_found: 'That application is not registered. Check the name under Admin console, Applications.',
  unknown_agent: 'The server does not know that agent yet. It appears after its first request.',
  unknown_tab: 'That tab does not exist.',
  unknown_page: 'That page does not exist.',
  unknown_category: 'That category does not exist.',
  unknown_action: 'That action is not supported by this version. Reload the page.',
  no_profile: 'There is no profile for this yet. It is created after the first matching request.',
  no_checkpoint: 'No checkpoint was saved for this run, so it cannot be resumed.',
  already_pending: 'This is already waiting for a decision. Check the list before sending it again.',
  busy: 'The server is busy with another request. Wait a moment and try again.',
  wait_a_few_seconds: 'That was asked too soon after the last time. Wait a few seconds and try again.',
  rate_limited: 'Too many requests in a short time. Wait a minute and try again.',
  reconcile_running: 'A reconciliation is already running. Wait for it to finish.',
  debug_mode_off: 'Debug mode is off. Turn it on under Debug, Setup, then try again.',
  coverage_disabled: 'Enforcement coverage is switched off. An admin can turn it on in the Admin console, Features.',
  connectors_disabled: 'Data connectors are switched off. An admin can turn them on in the Admin console, Features.',
  judges_disabled: 'Judges are switched off. An admin can turn them on in the Admin console, Features.',
  workforce_profile_recording_disabled: 'Recording of agent profiles is switched off. An admin can turn it on in the Admin console.',
  // the request itself
  invalid: 'Something in the request is not valid. Check what you entered and try again.',
  invalid_request: 'Something in the request is not valid. Check what you entered and try again.',
  invalid_json: 'The request could not be read. Reload the page and try again.',
  invalid_filter: 'That filter is not valid. Clear it or change it and try again.',
  invalid_window: 'That time range is not valid. Pick another range.',
  invalid_config: 'That setting is not valid. Check the value and save again.',
  invalid_target: 'That target is not valid. Pick one from the list.',
  invalid_import: 'That file could not be imported. Check its format and try again.',
  invalid_manifest: 'That manifest is not valid. Check it and try again.',
  invalid_dashboard: 'That dashboard definition is not valid. Check it and save again.',
  invalid_widget: 'That widget is not valid. Check its settings and save again.',
  invalid_breakpoints: 'Those breakpoints are not valid. Check them and save again.',
  invalid_approval_policy: 'That approval policy is not valid. Check it and save again.',
  invalid_promotion_target: 'That promotion target is not valid. Pick one from the list.',
  dataset_invalid: 'That dataset is not valid. Check its rows and try again.',
  too_large: 'That is too large to send. Make it smaller and try again.',
  body_too_large: 'That is too large to send. Make it smaller and try again.',
  method_not_allowed: 'This action is not supported by this version. Reload the page.',
  preview_not_computable: 'A preview cannot be computed for this yet. It needs more history.',
  workflow_revision_conflict_reload: 'Someone else changed this at the same time. Reload the page and apply your change again.',
  assurance_revision_conflict: 'Someone else changed this at the same time. Reload the page and apply your change again.',
  workflow_not_found_or_content_expired: 'That workflow, or its stored text, is no longer available.',
  workflow_content_refused_sealed: 'Stored text is sealed and cannot be shown to you.',
  assurance_refused_sealed: 'Stored text is sealed and cannot be shown to you.',
  // failures after the request was understood
  unreadable_answer: `The server answered, but the answer could not be read. ${TRY}`,
  read_failed: `The data could not be read. ${TRY}`,
  audit_failed: 'The change was not saved because it could not be written to the audit log. Try again.',
  apply_failed: `The change could not be applied. ${TRY}`,
  generation_refused: 'The model refused to produce this. Try again with different input.',
  gateway_start_failed: 'The gateway could not start. Check its settings under Admin console, Gateways.',
  stream_guard_unavailable: 'The streaming safety check is not available, so the request was not sent. Try again.',
  stream_guard_error: 'The streaming safety check failed, so the request was stopped. Try again.',
  blocked: 'A safety rule blocked this. Open Safety to see which rule and change or turn it off.',
}
for (const [k, v] of Object.entries(REFUSAL_WORDS)) if (!(k in ERROR_WORDS)) ERROR_WORDS[k] = v

/** A page's own 403 sentence, unless the server said the action is install-wide (403 `install_admin_required`, shared mode with
 * more than one organization): then the one sentence every install-wide page shows. `code` is the server's `error`. */
export function forbiddenWords(code, fallback) {
  return code === 'install_admin_required' ? REFUSAL_WORDS.install_admin_required : fallback
}

const CODE = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$|^[a-z]{3,}$/
const JS_ERROR = /\b(TypeError|ReferenceError|SyntaxError|RangeError|EvalError|URIError)\b|Cannot read propert|Cannot set propert|is not a function|is not defined|is not iterable|undefined is not|null is not|Unexpected (token|end of|character)|JSON\.parse|\n\s*at \S+ [(]|\n\s*at \S+:\d|\.jsx?:\d+|Maximum call stack|Minified React error|Objects are not valid as a React child/i
const NETWORK = /Failed to fetch|NetworkError|Load failed|Network request failed|ECONNREFUSED|ERR_CONNECTION|user aborted a request|signal is aborted/i

export const GENERIC_ERROR = `That did not work. ${TRY}`
export const UNEXPECTED_ERROR = 'Something unexpected went wrong in the dashboard. Reload the page; if it keeps happening, copy the details and send them to support.'
export const NETWORK_ERROR = 'The dashboard could not reach the server. Check that it is running (aq status), then try again.'

/** The sentence for an HTTP status that came with no usable message. */
export function statusWords(status) {
  const s = Number(status)
  if (s === 401) return 'You are signed out. Sign in again.'
  if (s === 403) return 'Your role does not allow this. Ask an admin for access.'
  if (s === 404) return 'That could not be found. It may have been removed; refresh the page.'
  if (s === 409) return 'Someone else changed this at the same time. Reload the page and try again.'
  if (s === 413) return 'That is too large to send. Make it smaller and try again.'
  if (s === 422 || s === 400) return 'Something in the request is not valid. Check what you entered and try again.'
  if (s === 429) return 'Too many requests in a short time. Wait a minute and try again.'
  if (s >= 500) return `The server had a problem (HTTP ${s}). ${TRY}`
  return GENERIC_ERROR
}

/** Words for a server code: the sentence for a listed code, else a generic sentence; the code stays in brackets so support can find it. */
export function codeWords(code) {
  const known = Object.prototype.hasOwnProperty.call(ERROR_WORDS, code)
  return known ? `${ERROR_WORDS[code]} (${code})` : `${GENERIC_ERROR} (${code})`
}

/** The sentence for anything an error site holds: a code, a server sentence, an Error, a {status, error} object. Never raw JavaScript text. */
export function errorWords(input) {
  if (input == null || input === '') return GENERIC_ERROR
  if (typeof input === 'object') {
    if (typeof input.code === 'string' && CODE.test(input.code)) return codeWords(input.code)
    const status = typeof input.status === 'number' ? input.status : null
    const msg = typeof input.message === 'string' ? input.message : typeof input.error === 'string' ? input.error : ''
    // an error the browser or React raised (TypeError, RangeError...): a network failure is worded as one, anything else is "unexpected"; its text is never shown
    if (/^(Type|Reference|Syntax|Range|Eval|URI)Error$/.test(input.name || '')) return NETWORK.test(msg) ? NETWORK_ERROR : UNEXPECTED_ERROR
    if (!msg) return status ? statusWords(status) : GENERIC_ERROR
    return errorWords(status && /^request failed/i.test(msg) ? { status } : msg)
  }
  const text = String(input).trim()
  if (!text) return GENERIC_ERROR
  if (CODE.test(text)) return codeWords(text)
  if (JS_ERROR.test(text)) return UNEXPECTED_ERROR
  if (NETWORK.test(text)) return NETWORK_ERROR
  const status = /^request failed \(HTTP (\d{3})\)$/i.exec(text)
  if (status) return statusWords(Number(status[1]))
  return text   // a sentence the server wrote for people
}
