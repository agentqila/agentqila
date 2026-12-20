import { createRoot } from 'react-dom/client'
import ConfirmDialog from './ConfirmDialog'

/** The dashboard's own confirm dialog as a promise, for the places that used the browser's window.confirm: it resolves true when the person
 *  confirms and false on Cancel, Escape or a click outside. It is the same ConfirmDialog (focus trap, Escape, Cancel focused first, focus
 *  returned to the button that opened it), so a mechanical swap keeps every behaviour of the dialog.
 *    if (!(await askConfirm({ title: 'Delete rule X', body: 'The proxy stops applying it.', confirmLabel: 'Delete', danger: true }))) return
 *  Without a DOM (a test run in node) it resolves true, so a handler under test is not left waiting. */
export function askConfirm({ title, body, confirmLabel = 'Confirm', danger = false, typeToConfirm = '' }) {
  if (typeof document === 'undefined') return Promise.resolve(true)
  return new Promise((resolve) => {
    const root = createRoot(document.createElement('div'))   // detached: the dialog renders into its own host at the end of <body>
    const done = (ok) => { resolve(ok); setTimeout(() => root.unmount(), 0) }
    root.render(<ConfirmDialog title={title} body={body} confirmLabel={confirmLabel} danger={danger} typeToConfirm={typeToConfirm} onConfirm={() => Promise.resolve(true)} onClose={(out) => done(out === true)} />)
  })
}
