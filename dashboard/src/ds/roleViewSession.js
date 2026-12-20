// The browser-side state of role-based views that is not React: the role being previewed and the auth epoch last seen.
// api.js reads it on every call (the preview header on GETs only; the epoch from every response). Nothing is stored: a
// preview lasts until Exit or the page closes ("nothing persists: exit = stop sending the header", spec 4.3).
import { PREVIEW_HEADER, epochChanged, isCapabilityRefusal, previewValue } from './roleViews.js'

let preview = null            // {role, name, node, value}
let epoch = null
const previewListeners = new Set()
const accessListeners = new Set()

export const getPreview = () => preview

/** Start previewing a role (a preset id or a custom role id). Returns false for an id the header cannot carry. */
export function startPreview(role, name = '', node = '') {
  const value = previewValue(role, node)
  if (!value) return false
  preview = { role, name: name || role, node: node || '', value }
  previewListeners.forEach(f => f(preview))
  return true
}

export function stopPreview() {
  if (!preview) return
  preview = null
  previewListeners.forEach(f => f(null))
}

/** Headers to add to a request: the preview header on a read (GET/HEAD) only; a write is never sent as a preview. */
export function previewHeaders(method = 'GET') {
  const m = String(method || 'GET').toUpperCase()
  return preview && (m === 'GET' || m === 'HEAD') ? { [PREVIEW_HEADER]: preview.value } : {}
}

export const onPreviewChange = (f) => { previewListeners.add(f); return () => previewListeners.delete(f) }
export const onAccessChange = (f) => { accessListeners.add(f); return () => accessListeners.delete(f) }

/** Called with every response's X-CC-Epoch header: a different value than the last one means "your access changed". */
export function noteEpoch(value) {
  if (value == null || value === '') return false
  const changed = epochChanged(epoch, value)
  epoch = String(value)
  if (changed) accessListeners.forEach(f => f('epoch'))
  return changed
}

/** Called with a 403 answer's status and parsed body: `capability_required` means the permission is gone, refetch the view. */
export function noteRefusal(status, body) {
  if (!isCapabilityRefusal(status, body)) return false
  accessListeners.forEach(f => f('capability_required'))
  return true
}

/** Test and sign-out reset. */
export function resetRoleViewSession() { preview = null; epoch = null; previewListeners.forEach(f => f(null)) }
