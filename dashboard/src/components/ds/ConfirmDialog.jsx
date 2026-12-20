import { useRef, useState } from 'react'
import Modal from './Modal'
import { isScopeChange } from '../../api'
import Alert from './Alert'

// Confirm a revoke, removal, unbind or archive. onConfirm returns a Promise; its error stays in the dialog, its
// result goes to onClose(result).
// Cancel takes the first focus (data-autofocus): the safe button. `confirmDisabled` keeps Confirm off until a form is valid.
// `typeToConfirm` (a name) adds a field: Confirm stays off until that exact name is typed (for what cannot be taken back).
export default function ConfirmDialog({ title, body, confirmLabel = 'Confirm', danger = false, confirmDisabled = false, typeToConfirm = '', onConfirm, onClose }) {
  const [busy, setBusy] = useState(false)
  const [typed, setTyped] = useState('')
  const typedOk = !typeToConfirm || typed.trim() === typeToConfirm
  confirmDisabled = confirmDisabled || !typedOk
  const [error, setError] = useState('')
  const pending = useRef(false)
  const go = async () => {
    if (pending.current || confirmDisabled) return
    pending.current = true
    setBusy(true)
    setError('')
    try {
      const out = await onConfirm()
      onClose && onClose(out)
    } catch (e) {
      if (!isScopeChange(e)) setError(e.message || 'failed')
      pending.current = false
      setBusy(false)
    }
  }
  return (
    <Modal title={title} dismissible={!busy} onClose={() => onClose && onClose()} testid="confirm-dialog">
      <div className="px-5 py-4 text-sm text-gray-300 space-y-3">
        {body && <div>{body}</div>}
        {typeToConfirm ? (
          <label className="block text-xs text-gray-400 space-y-1">
            <span>Type <code className="text-gray-200" data-testid="confirm-type-name">{typeToConfirm}</code> to confirm</span>
            <input type="text" value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck={false} data-testid="confirm-type-input"
              className="w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 font-mono focus:outline-none focus:border-red-400/40" />
          </label>
        ) : null}
        {error && <Alert>{error}</Alert>}
      </div>
      <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
        <button type="button" data-autofocus onClick={() => onClose && onClose()} disabled={busy} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs disabled:opacity-50">Cancel</button>
        <button type="button" onClick={go} disabled={busy || confirmDisabled}
          className={`px-3 py-1.5 rounded text-xs font-semibold disabled:opacity-50 ${danger
            ? 'bg-red-500/20 border border-red-500/30 text-red-200 hover:bg-red-500/30'
            : 'bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 hover:bg-cyan-500/30'}`}>
          {busy ? 'Working…' : confirmLabel}
        </button>
      </div>
    </Modal>
  )
}
