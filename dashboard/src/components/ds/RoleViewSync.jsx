import { useEffect, useState } from 'react'
import { Navigate, useLocation } from 'react-router-dom'
import { useStore } from '../../store'
import { roleViewApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { ACCESS_CHANGED, landingPath, previewBannerText } from '../../ds/roleViews'
import { onAccessChange, onPreviewChange, stopPreview, getPreview } from '../../ds/roleViewSession'

const BAR = 'sticky top-0 z-50 flex items-center justify-between gap-3 px-4 py-1.5 text-xs border-b'

// The two always-visible notices of role-based views: the preview banner ("Previewing <role> - Exit") and "Your access changed".
// Presentational, so a render test covers them.
export function RoleViewBanners({ view, preview, accessChanged, onExit, onDismiss }) {
  const text = previewBannerText(view) || (preview ? `Previewing ${preview.name}` : '')
  return (
    <>
      {text ? (
        <div className={`${BAR} border-amber-400/40 bg-amber-500/20 text-amber-100`} role="status" data-testid="preview-banner">
          <span>{text} <span className="text-amber-200/80">(read-only: you see what this role sees)</span></span>
          <button type="button" className="px-2 py-0.5 rounded border border-amber-300/50 hover:bg-amber-400/20" onClick={onExit} data-testid="preview-exit">Exit</button>
        </div>
      ) : null}
      {accessChanged ? (
        <div className={`${BAR} border-sky-400/40 bg-sky-500/15 text-sky-100`} role="status" data-testid="access-changed">
          <span>{ACCESS_CHANGED}. Your navigation and pages were refreshed.</span>
          <button type="button" className="px-2 py-0.5 rounded border border-sky-300/50 hover:bg-sky-400/20" onClick={onDismiss} data-testid="access-changed-dismiss">Dismiss</button>
        </div>
      ) : null}
    </>
  )
}

/**
 * Reads GET /api/me/view into the store when the server has the flag on (catalog context `role_views`), and again whenever the
 * auth epoch moves, a 403 capability_required arrives, the previewed role changes or the scope changes. With the flag off it does
 * nothing and renders nothing.
 */
export default function RoleViewSync() {
  const ctx = useStore(s => s.catalogContext)
  const user = useStore(s => s.user)
  const view = useStore(s => s.roleView)
  const accessChanged = useStore(s => s.accessChanged)
  const scopeEpoch = useStore(s => s.scopeEpoch)
  const setRoleView = useStore(s => s.setRoleView)
  const setLoaded = useStore(s => s.setRoleViewLoaded)
  const setAccessChanged = useStore(s => s.setAccessChanged)
  const [tick, setTick] = useState(0)
  const [preview, setPreview] = useState(() => getPreview())
  const on = !!(ctx && ctx.role_views === true && user)

  useEffect(() => {
    if (!on) return undefined
    const offA = onAccessChange(() => { setAccessChanged(true); setTick(n => n + 1) })
    const offP = onPreviewChange(p => { setPreview(p); setTick(n => n + 1) })
    return () => { offA(); offP() }
  }, [on])

  useEffect(() => {
    if (!on) { setRoleView(null); setLoaded(false); return undefined }
    let live = true
    roleViewApi.me().then(v => { if (live) { setRoleView(v); setLoaded(true) } })
      .catch(e => { if (!live || isScopeChange(e)) return; setRoleView(null); setLoaded(true) })  // unavailable: the shells keep their own navigation
    return () => { live = false }
  }, [on, tick, scopeEpoch, user && user.username])

  if (!on) return null
  return <RoleViewBanners view={view} preview={preview} accessChanged={accessChanged} onExit={stopPreview} onDismiss={() => setAccessChanged(false)} />
}

/**
 * The index of the app (`/`, a workspace's front page): sends a restricted person to their role's landing page. Waits for the first
 * read of the view when the flag is on; with the flag off, or no restriction, it renders its children untouched.
 */
export function RoleLanding({ ws = null, children }) {
  const ctx = useStore(s => s.catalogContext)
  const view = useStore(s => s.roleView)
  const loaded = useStore(s => s.roleViewLoaded)
  const location = useLocation()
  if (!ctx || ctx.role_views !== true) return children
  if (!loaded) return <div className="text-xs text-cyan-400 font-mono animate-pulse p-4" role="status">Opening your home page…</div>
  const to = landingPath(view, ws)
  if (to && to !== location.pathname) return <Navigate to={to} replace />
  return children
}
