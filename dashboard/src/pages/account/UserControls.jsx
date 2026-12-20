import { useState } from 'react'
import Modal from '../../components/ds/Modal'
import Alert from '../../components/ds/Alert'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import CopyField from '../../components/ds/CopyField'
import { r1Api } from '../../workspaceApi'
import { activeControl, resetControl, RESET_WARNING, roleControl } from '../../ds/accessView'
import { ManagedPill } from './AccessParts'

export const SELECT = 'bg-white/5 border border-white/20 rounded px-1.5 py-0.5 text-xs text-gray-200 disabled:opacity-50'
export const SMALL_BTN = 'px-2 py-0.5 rounded bg-white/5 border border-white/15 cc-text-meta font-mono text-gray-300 hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed'
const stop = e => e.stopPropagation()

// The role dropdown (a fixed set); when it is off, the reason is written next to it.
export function RoleCell({ person, people, roles, busy, onRole }) {
  const ctl = roleControl(person, people)
  if (person.managed) return <span><span className="font-mono text-gray-300">{person.role || '—'}</span> <ManagedPill /></span>
  if (!person.local) return <span className="text-gray-500" title={ctl.reason}>{person.role || 'from IdP group'}</span>
  const options = roles.includes(person.role) || !person.role ? roles : [person.role, ...roles]
  return (
    <span onClick={stop}>
      <select className={SELECT} aria-label={`Role of ${person.id}`} value={person.role} disabled={ctl.disabled || busy}
        title={ctl.reason || undefined} onChange={e => onRole(person, e.target.value)} data-testid={`role-${person.id}`}>
        {options.map(r => <option key={r} value={r}>{r}</option>)}
      </select>
      {ctl.reason ? <span className="block cc-text-meta text-gray-500" data-testid={`role-reason-${person.id}`}>{ctl.reason}</span> : null}
    </span>
  )
}

export function ActiveCell({ person, people, busy, onActive }) {
  const ctl = activeControl(person, people)
  return (
    <span onClick={stop}>
      <button type="button" className={SMALL_BTN} disabled={ctl.disabled || busy} title={ctl.reason || undefined}
        onClick={() => onActive(person, ctl.next)} data-testid={`active-${person.id}`}>{ctl.label}</button>
    </span>
  )
}

export function ResetCell({ person, viewerIsAdmin, busy, onReset }) {
  const ctl = resetControl(person, viewerIsAdmin)
  if (!ctl.visible) return null
  return (
    <span onClick={stop}>
      <button type="button" className={SMALL_BTN} disabled={busy} onClick={() => onReset(person)} data-testid={`reset-${person.id}`}>{ctl.label}</button>
    </span>
  )
}

// A one-time password in a dialog that cannot be dismissed by accident: it lives in the caller's state only and is dropped on Done.
export function PasswordShown({ title, password, warning = RESET_WARNING, onDone, testid = 'reset-password-shown' }) {
  return (
    <Modal title={title} dismissible={false} testid={testid}>
      <div className="px-5 py-4 space-y-3">
        <Alert>{warning}</Alert>
        <CopyField value={password} label="One-time password" testid="reset-password-value" />
      </div>
      <div className="flex justify-end px-5 py-3 border-t border-white/5">
        <button type="button" data-autofocus className={SMALL_BTN} onClick={onDone} data-testid="reset-done">Done</button>
      </div>
    </Modal>
  )
}

// The new password is in the server's one answer; it lives in this dialog's state only and is dropped on Done.
export function ResetDialogs({ person, onClose }) {
  const [password, setPassword] = useState('')
  if (password) return <PasswordShown title={`New password for ${person.id}`} password={password} onDone={() => { setPassword(''); onClose(true) }} />
  return (
    <ConfirmDialog title={`Reset password for ${person.id}?`} confirmLabel="Reset password" danger
      body={<span>Their current password stops working at once and a new one is generated. It is shown to you once; nobody can read it again.</span>}
      onConfirm={() => r1Api.resetPassword(person.id).then(d => d.password)}
      onClose={pw => (pw ? setPassword(pw) : onClose(false))} />
  )
}
