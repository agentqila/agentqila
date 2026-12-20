import React, { useId } from 'react'
import DialogLayer from './DialogLayer'

// The frame shared by CreateDialog and ConfirmDialog (and the other dialogs built on it): a centred panel over a dimmed page.
// DialogLayer gives it the keyboard behaviour (focus trap, inert page behind, Escape, scroll lock, focus restore); here are the
// name and description: the title labels it, `description` (optional text) is read with it. dismissible={false} ignores Escape
// and a click on the backdrop (for a step that must be answered, e.g. a key shown once).
export default function Modal({ title, onClose, children, testid, wide = false, description, dismissible = true }) {
  const titleId = useId()
  const descId = useId()
  const close = () => { if (dismissible && onClose) onClose() }
  return (
    <DialogLayer onClose={onClose} dismissible={dismissible}>
      <div className="fixed inset-0 z-50 flex items-start justify-center pt-[10vh]" role="dialog" aria-modal="true"
        aria-labelledby={titleId} aria-describedby={description ? descId : undefined} data-testid={testid}>
        <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={close} />
        <div data-dialog-panel tabIndex={-1} className={`relative w-full ${wide ? 'max-w-2xl' : 'max-w-lg'} max-h-[80vh] overflow-y-auto bg-[#0d1117] border border-white/20 rounded-xl shadow-2xl`}>
          <div className="flex items-center justify-between px-5 py-3 border-b border-white/10">
            <h2 id={titleId} className="text-sm font-bold text-white">{title}</h2>
            <button type="button" onClick={close} disabled={!dismissible} aria-label="Close"
            className="text-gray-600 hover:text-gray-300 p-1">&#10005;</button>
          </div>
          {description ? <p id={descId} className="px-5 pt-3 cc-text-meta text-gray-300">{description}</p> : null}
          {children}
        </div>
      </div>
    </DialogLayer>
  )
}
