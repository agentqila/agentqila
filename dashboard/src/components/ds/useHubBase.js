import { useLocation } from 'react-router-dom'
import { parseWsPath, wsPath } from '../../shell'
import { useStore } from '../../store'

/** True for a shared-mode principal without an org-level read: the org-wide numbers a headline would fetch are not theirs to read. */
export function useLimited() {
  const ctx = useStore((s) => s.catalogContext)
  return !!ctx && ctx.mode === 'shared' && !ctx.org_wide
}

/**
 * Whether a headline may fetch organization-wide data now: 'wait' while the shell's catalog context is not read yet (the mode and the
 * principal's reach are unknown, so nothing org-wide is asked), 'limited' for a shared-mode principal without an org-level read,
 * else 'ok'.
 */
export function useOrgRead() {
  const ctx = useStore((s) => s.catalogContext)
  if (!ctx) return 'wait'
  return ctx.mode === 'shared' && !ctx.org_wide ? 'limited' : 'ok'
}

/** A page path in the current mode: `/incidents` stays as it is, and becomes `/w/<ws>/incidents` inside a workspace. */
export function useWsTo() {
  const { pathname } = useLocation()
  const inWs = parseWsPath(pathname)
  return (to) => (inWs ? wsPath(inWs.ws, to) : to)
}
