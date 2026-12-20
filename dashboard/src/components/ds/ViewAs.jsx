import React, { useEffect, useState } from 'react'
import { restoreViewAs, startViewAs, stopViewAs } from '../../api'
import { useStore } from '../../store'
import { bannerText, canViewAs, getViewAs, minutesLeft, onViewAsChange, roleChoices, whyNoSwitcher } from '../../ds/viewAs'

const BAR = 'sticky top-0 z-50 flex flex-wrap items-center justify-between gap-3 px-4 py-1.5 text-xs border-b border-amber-400/40 bg-amber-500/20 text-amber-100'
const FOCUS = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400'

/* The persistent banner while a preview runs: "Viewing as Department admin of Engineering, read-only. Exit". Presentational
   (a render test covers it); `ViewAsBanner` below connects it to the session. role="status" so a screen reader hears it start. */
export function ViewAsBannerView({ session, minutes, onExit, failure = '' }) {
  if (!session) return null
  return (
    <div className={BAR} role="status" data-testid="view-as-banner">
      <span>
        <strong className="font-semibold">{bannerText(session)}</strong>{' '}
        <span className="text-amber-200/80">You see what this role sees; nothing can be changed.{minutes !== null && minutes !== undefined ? ` Ends in ${minutes} min.` : ''}</span>
        {failure ? <span role="alert" className="ml-2 text-red-200">{failure}</span> : null}
      </span>
      <button type="button" onClick={onExit} data-testid="view-as-exit"
        className={`px-2 py-0.5 rounded border border-amber-300/50 hover:bg-amber-400/20 ${FOCUS}`}>Exit</button>
    </div>
  )
}

/* Mounted once in the shell: restores a preview after a reload, ends it when its time is up, and shows the banner. */
export default function ViewAsBanner() {
  const [session, setSession] = useState(() => getViewAs())
  const [now, setNow] = useState(() => Date.now())
  const [failure, setFailure] = useState('')
  const user = useStore(s => s.user)
  useEffect(() => onViewAsChange(setSession), [])
  useEffect(() => { if (user) restoreViewAs() }, [user && user.username])  // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!session) return undefined
    const t = setInterval(() => setNow(Date.now()), 15000)
    return () => clearInterval(t)
  }, [session && session.session])
  const minutes = session ? minutesLeft(session.expires_at, now) : null
  useEffect(() => { if (session && minutes === 0) stopViewAs() }, [minutes, session && session.session])
  const exit = async () => { setFailure(''); try { await stopViewAs() } catch { setFailure('Could not end the preview.') } }
  return <ViewAsBannerView session={session} minutes={minutes} onExit={exit} failure={failure} />
}

/* The role chooser next to the level switcher, for an org admin on a shared install; disabled with its reason otherwise (never
   a silent absence). Choosing a role starts the preview: the banner appears and every leveled read is answered as that role. */
export function ViewAsMenu({ options, ctx: given }) {
  const stored = useStore(s => s.catalogContext)
  const ctx = given || stored
  const [session, setSession] = useState(() => getViewAs())
  const [open, setOpen] = useState(false)
  const [pick, setPick] = useState('')
  const [failure, setFailure] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => onViewAsChange(setSession), [])
  const gate = canViewAs(ctx)
  if (session) return null  // the banner carries Exit
  const orgName = useStore(s => s.catalogContext && s.catalogContext.org_name)
  const choices = roleChoices(options, orgName)
  const start = async () => {
    const c = choices.find(x => x.id === pick)
    if (!c) return
    setBusy(true); setFailure('')
    try { await startViewAs(c.target); setOpen(false) } catch (e) { setFailure(e.message) } finally { setBusy(false) }
  }
  return (
    <div className="inline-flex flex-wrap items-center gap-2 text-xs font-mono" data-testid="view-as-menu">
      <button type="button" disabled={!gate.ok} aria-expanded={open} aria-describedby={gate.ok ? undefined : 'view-as-reason'}
        onClick={() => setOpen(o => !o)} data-testid="view-as-open"
        className={`px-2 py-1 rounded-lg border border-white/10 bg-white/5 text-gray-300 hover:border-white/20 disabled:opacity-50 disabled:cursor-not-allowed ${FOCUS}`}>
        View as…
      </button>
      {!gate.ok ? <span id="view-as-reason" className="text-gray-500" data-testid="view-as-reason">{gate.reason}</span> : null}
      {gate.ok && open ? (
        <span className="inline-flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-1 text-gray-400">
            <span>Role</span>
            <select data-testid="view-as-select" value={pick} onChange={e => setPick(e.target.value)}
              className={`bg-white/5 border border-white/10 rounded px-2 py-1 text-gray-200 ${FOCUS}`}>
              <option value="">Choose a role</option>
              {choices.map(c => <option key={c.id} value={c.id}>{c.label}</option>)}
            </select>
          </label>
          <button type="button" disabled={!pick || busy} onClick={start} data-testid="view-as-start"
            className={`px-2 py-1 rounded-lg border border-cyan-400/40 bg-cyan-400/10 text-cyan-300 disabled:opacity-50 ${FOCUS}`}>
            Start preview (read-only, 30 min)
          </button>
        </span>
      ) : null}
      {failure ? <span role="alert" className="text-red-300">{failure}</span> : null}
    </div>
  )
}

/* "Why is there no switcher": one line on a leveled page whose levels are hidden. Plus, on a single-user install, the disabled
   View as with its reason. */
export function LevelNote({ options, state, ctx: given }) {
  const stored = useStore(s => s.catalogContext)
  const ctx = given || stored
  const text = whyNoSwitcher({ ctx, options, state })
  if (!text) return null
  return (
    <div className="flex flex-wrap items-center gap-3 text-xs text-gray-400" data-testid="view-level-why">
      <span role="note">{text}</span>
      {ctx && ctx.mode && ctx.mode !== 'shared' ? <ViewAsMenu options={options} ctx={ctx} /> : null}
    </div>
  )
}

/* A "View as admin" button for a row of Admin > Departments or Workspaces: starts the preview of that department's or
   workspace's admin directly (the server refuses what the person may not preview). */
export function ViewAsButton({ target, label }) {
  const ctx = useStore(s => s.catalogContext)
  const gate = canViewAs(ctx)
  const [failure, setFailure] = useState('')
  if (!gate.ok) return null  // the level chooser explains why; a row does not repeat it
  return (
    <span className="inline-flex items-center gap-2">
      <button type="button" data-testid="view-as-row" aria-label={label}
        onClick={async e => { e.stopPropagation(); setFailure(''); try { await startViewAs(target) } catch (err) { setFailure(err.message) } }}
        className={`px-2 py-0.5 text-xs rounded border border-white/10 text-cyan-300 hover:border-cyan-400/40 ${FOCUS}`}>View as admin</button>
      {failure ? <span role="alert" className="text-xs text-red-300">{failure}</span> : null}
    </span>
  )
}
