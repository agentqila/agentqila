// What a content panel says about stored text. Pure (no DOM, no fetch) so `node --test` checks it.
export const CONTENT_FORBIDDEN = 'Your role cannot view stored text. Ask an admin or an operator.'
export const SIGNED_OUT = 'Signed out — sign in again.'
export const CONTENT_NONE = 'No stored text for this call. Content storage is off by default; set CC_PROXY_STORE_CONTENT=1 on the proxy to keep redacted text.'

const NOTES = {
  redacted: 'Stored redacted: PII and secrets replaced.',
  tokenized: 'Stored with PII as vault tokens; secrets redacted.',
  legacy: 'Stored before redaction existed; shown redacted.',
}

// Encrypted and sealed content is never sent to the browser. The panel shows a marked placeholder instead of an
// empty box, so it is clear the text exists but is withheld on purpose (and not "off" or "lost").
export const WITHHELD = {
  encrypted: 'Encrypted: the text is kept as ciphertext and is not shown here.',
  sealed: 'Sealed: only a hash was kept. The text cannot be shown or restored.',
}
export const MASK = '▒▒▒▒▒▒▒▒▒▒▒▒'
export const maskedText = (content) => (content && content.withheld ? `${MASK}  ${WITHHELD[content.protection] || 'Withheld by the privacy mode.'}` : '')

export function contentState(status, data) {
  if (status === 401) return { kind: 'signed_out', message: SIGNED_OUT }
  if (status === 403) return { kind: 'forbidden', message: CONTENT_FORBIDDEN }
  if (status >= 400) return { kind: 'error', message: (data && data.error) || `HTTP ${status}` }
  if (!data || data.stored === false) return { kind: 'not_stored', message: (data && data.error) || CONTENT_NONE }
  if (data.error) return { kind: 'error', message: data.error }
  if (data.withheld) return { kind: 'withheld', message: WITHHELD[data.protection] || 'Withheld by the privacy mode.' }
  return { kind: 'ok', message: NOTES[data.protection] || '' }
}

// The /api/content JSON plus `error` for every non-ok state (the panels already hide text when `error` is set)
// and `_state` for the sentence to show instead.
export async function readContent(res) {
  let data = null
  try { data = await res.json() } catch (_) { data = null }
  const state = contentState(res.status, data)
  const base = data && typeof data === 'object' ? data : {}
  return { ...base, error: state.kind === 'ok' || state.kind === 'withheld' ? undefined : state.message, _state: state }
}

export function contentNote(content) {
  if (content && content.withheld) return maskedText(content)
  return (content && content._state && content._state.kind !== 'ok' && content._state.message) || CONTENT_NONE
}

export function storageBanner(status) {
  return status && status.message ? status.message : ''
}

// Green only from a complete verify (nothing failed, nothing unresolved) or, before any verify, when every row is restorable.
export function allVerified(verifyResult, restorableCount, total) {
  if (verifyResult) return verifyResult.failed === 0 && !verifyResult.incomplete && verifyResult.verified > 0
  return restorableCount === total && total > 0
}
