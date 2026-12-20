import { useEffect, useRef } from 'react'
import { askConfirm } from './askConfirm'
import { useBlocker } from 'react-router-dom'

const guards = new Set()
const pending = () => [...guards].some(g => g.current)

export default function useUnsavedChanges(dirty) {
  const ref = useRef(dirty)
  ref.current = dirty
  useEffect(() => { guards.add(ref); return () => guards.delete(ref) }, [])
}

// One guard under the data router: links, tabs, programmatic navigation and browser Back.
export function UnsavedChangesGuard() {
  const handled = useRef(null)
  const blocker = useBlocker(({ currentLocation, nextLocation }) => pending() &&
    `${currentLocation.pathname}${currentLocation.search}` !== `${nextLocation.pathname}${nextLocation.search}`)
  useEffect(() => {
    if (blocker.state !== 'blocked') { handled.current = null; return }
    if (handled.current === blocker.location) return
    handled.current = blocker.location
    askConfirm({ title: 'Leave this page?', body: 'You have unsaved changes. Leaving now discards them.', confirmLabel: 'Leave and discard', danger: true }).then(ok => (ok ? blocker.proceed() : blocker.reset()))
  }, [blocker])
  useEffect(() => {
    const unload = e => { if (pending()) { e.preventDefault(); e.returnValue = '' } }
    window.addEventListener('beforeunload', unload)
    return () => window.removeEventListener('beforeunload', unload)
  }, [])
  return null
}
