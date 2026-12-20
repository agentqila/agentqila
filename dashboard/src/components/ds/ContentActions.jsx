import React, { useState } from 'react'
import { apiFetch } from '../../api'
import CreateDialog from './CreateDialog'
import ConfirmDialog from './ConfirmDialog'
import Modal from './Modal'
import { useIsAdmin } from './Wf'
import { purgeDays, purgeOld, purgeSentence, restoreContent, restoreOffer } from '../../ds/contentActions'

const BTN = 'px-3 py-1.5 rounded border text-xs font-mono disabled:opacity-50 disabled:cursor-not-allowed'

/* "Restore original" for a stored, vault-tokenized text. Shown only for such rows; enabled only when the row is
   restorable and the user holds the restore permission. A reason is required and written to the audit log by the server.
   The restored text is shown once in a dialog and kept nowhere else. */
export function RestoreButton({ packetId, content }) {
  const isAdmin = useIsAdmin()
  const offer = restoreOffer(content, isAdmin)
  const [asking, setAsking] = useState(false)
  const [shown, setShown] = useState(null)
  if (!offer.show) return null
  const ask = async v => {
    const r = await restoreContent(apiFetch, packetId, v.reason)
    if (!r.ok) throw new Error(r.message)
    setShown(r)
    return r
  }
  return (
    <>
      <button type="button" disabled={!offer.enabled} title={offer.reason} data-testid="restore-original"
        onClick={e => { e.stopPropagation(); setAsking(true) }} className={`${BTN} border-amber-400/40 text-amber-200`}>Restore original</button>
      {asking ? (
        <CreateDialog title="Restore the original text" submitLabel="Restore" onClose={() => setAsking(false)} onSubmit={ask}
          note="The reason and your name are written to the audit log."
          fields={[{ name: 'reason', label: 'Reason', type: 'textarea', required: true, placeholder: 'Why this text is needed', help: 'At most 400 characters.' }]} />
      ) : null}
      {shown ? (
        <Modal title="Restored text" onClose={() => setShown(null)} testid="restored-text">
          <div className="px-5 py-4 space-y-2 text-sm text-gray-300">
            {shown.complete ? null : <p className="text-amber-300 text-xs">{shown.unresolved} token(s) could not be restored and stay as tokens.</p>}
            <pre className="whitespace-pre-wrap font-mono text-xs max-h-96 overflow-auto">{shown.original}</pre>
            <p className="text-[11px] text-gray-500">This text is not kept by the page. Closing this dialog discards it.</p>
          </div>
        </Modal>
      ) : null}
    </>
  )
}

/* "Delete old data": removes rows older than N days (admin: the delete permission). Confirmed, and the server audits it. */
export function PurgeAction() {
  const isAdmin = useIsAdmin()
  const [asking, setAsking] = useState(false)
  const [days, setDays] = useState(null)
  const [done, setDone] = useState('')
  const start = async v => {
    const d = purgeDays(v.days)
    if (d.error) throw new Error(d.error)
    setDays(d.days)
  }
  return (
    <div className="space-y-1" data-testid="purge-action">
      <button type="button" disabled={!isAdmin} title={isAdmin ? '' : 'Needs the delete permission (admin role)'} onClick={() => setAsking(true)}
        className={`${BTN} border-red-400/40 text-red-200`}>Delete old data</button>
      {done ? <div role="status" className="text-xs font-mono text-cyan-300" data-testid="purge-result">{done}</div> : null}
      {asking && days === null ? (
        <CreateDialog title="Delete old data" submitLabel="Continue" onClose={() => setAsking(false)} onSubmit={start}
          fields={[{ name: 'days', label: 'Keep the last', type: 'number', required: true, min: 1, default: '30', help: 'days. Everything older is deleted for good.' }]} />
      ) : null}
      {days !== null ? (
        <ConfirmDialog title="Delete data older than this?" danger confirmLabel="Delete"
          body={<>All run, telemetry and stored-content rows older than <b>{days}</b> day{days === 1 ? '' : 's'} are deleted and cannot be brought back. The action is written to the audit log.</>}
          onConfirm={async () => {
            const r = await purgeOld(apiFetch, days)
            if (!r.ok) throw new Error(r.message)
            return purgeSentence(r, days)
          }}
          onClose={out => { if (typeof out === 'string') setDone(out); setDays(null); setAsking(false) }} />
      ) : null}
    </div>
  )
}
