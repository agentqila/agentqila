import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import './modern.css'
import { normalizeToast, pushToast } from '../ds/toasts'
import './modernLight.css'
import AlertBell from '../components/ds/AlertBell'
import Icon from './Icon'
import ScopeSidebar from './ScopeSidebar'
import { setUiMode, writeTheme, resolveTheme, subscribeTheme } from './uiMode'
import { useUiMode } from './useUiMode'
import { useNavGroups } from './useNavGroups'
import { currentOf, filterRows, kidRuns, paletteRows, subgroupOpen } from './modernNav'
import { headerFocusTarget } from '../ds/navGroup'
import { crumbKind } from '../ds/topBar'
import { useStore } from '../store'
import { apiFetch, clearAuth, rememberedWorkspace } from '../api'
import { accountNav, accountNavFor, areasFor, breadcrumbs, navFor, nodePath, parseWsPath, searchPages, workspaceNavFor } from '../shell'
import { navItemAllowed, useExcludedMap } from '../ds/capability'
import { applyViewToGroups, filterAccountSections } from '../ds/roleViews'
import { debugOnFrom } from '../ds/debugSetup'
import { navTarget } from '../ds/sidebarNav'
import { isWorkspaceAdmin } from '../ds/applicationsView'
import { badgeText } from '../ds/incidentsBoard'
import { BUNDLE_VERSION, footerLine } from '../versionInfo'
import { usePolling } from '../components/ds/usePolling'
import DialogLayer from '../components/ds/DialogLayer'
import DebugBanner from '../components/DebugBanner'
import LiveUpdates from '../components/ds/LiveUpdates'
import ScopeSelector from '../components/ScopeSelector'
import { SkipLink, MAIN_ID } from '../components/ds/NavFrame'
import SidebarResizer, { useSidebarWidth } from '../components/ds/SidebarResizer'

const NAV_KEY = 'cc.modern-nav'
const SB_KEY = 'cc.modern-sb'
const lsGet = (k, d) => { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v) } catch { return d } }
const lsSet = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)) } catch { /* blocked storage: the state lasts for the page */ } }
const wide = () => typeof window !== 'undefined' && window.innerWidth > 900

function useTheme() {
  const [theme, setTheme] = useState(resolveTheme)
  useEffect(() => subscribeTheme(() => setTheme(resolveTheme())), [])  // the Profile page (or another tab's menu) changed it
  const toggle = useCallback(() => writeTheme(theme === 'light' ? 'dark' : 'light'), [theme])
  return [theme, toggle]
}

function useIncidentBadge() {
  const [text, setText] = useState(null)
  usePolling(async () => {
    const r = await apiFetch('/api/incidents/summary', { keepSession: true })
    setText(badgeText(r.ok ? await r.json() : null))
  }, 60000, [])
  return text
}

function VersionLine() {
  const [api, setApi] = useState(null)
  useEffect(() => {
    let live = true
    apiFetch('/api/version').then(r => (r.ok ? r.json() : null)).then(d => { if (live) setApi(d) }).catch(() => {})
    return () => { live = false }
  }, [])
  return <div className="mx-ver" title="Page, server and core version">{footerLine(BUNDLE_VERSION, api)}</div>
}

// ---- toasts (the same cc-toast event the classic toasts use) ----
let seq = 0
function Toasts() {
  const [list, setList] = useState([])
  useEffect(() => {
    const on = (e) => {
      const t = normalizeToast(e.detail)
      const id = ++seq
      setList(p => pushToast(p, t, id))
      if (t.duration) setTimeout(() => setList(p => p.filter(x => x.id !== id)), t.duration)   // an error stays until it is dismissed
    }
    window.addEventListener('cc-toast', on)
    return () => window.removeEventListener('cc-toast', on)
  }, [])
  return (
    <div className="mx-toasts" aria-live="polite" aria-atomic="true" data-testid="modern-toasts">
      {list.map(t => <div key={t.id} role={t.role} className={`mx-toast ${t.type || 'info'}`}><span>{t.message}</span>{t.sticky ? <button type="button" onClick={() => setList(p => p.filter(x => x.id !== t.id))} aria-label="Dismiss this message" data-testid="toast-dismiss" style={{ marginLeft: 8, background: 'none', border: '1px solid currentColor', borderRadius: 4, color: 'inherit', cursor: 'pointer', padding: '0 6px' }}>Dismiss</button> : null}</div>)}
    </div>
  )
}

// ---- command palette (Ctrl/Cmd+K): every page and tab of the nav, catalog nodes, and a few actions ----
export function Palette({ rows, actions, nodes, ws, isAdmin, theme, onClose }) {
  const navigate = useNavigate()
  const [q, setQ] = useState('')
  const [idx, setIdx] = useState(0)
  const shown = useMemo(() => {
    const pages = filterRows(rows, q)
    const found = q.trim() ? searchPages(q, { isAdmin, nodes, ws, limit: 8 }).filter(r => r.type !== 'page').map(r => ({ label: `${r.type === 'namespace' ? 'Namespace' : 'Catalog'} / ${r.label}`, to: r.path, icon: 'db', group: 'Catalog' })) : []
    const acts = filterRows(actions, q).map(a => ({ ...a, group: 'Actions' }))
    return [...pages, ...found, ...acts]
  }, [rows, actions, nodes, ws, isAdmin, q])
  const run = (r) => { onClose(); if (r.run) r.run(); else navigate(r.to) }
  const onKey = (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setIdx(i => Math.min(i + 1, shown.length - 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setIdx(i => Math.max(i - 1, 0)) }
    else if (e.key === 'Enter' && shown[idx]) { e.preventDefault(); run(shown[idx]) }
  }
  useEffect(() => { document.querySelector('.mx-cmdk [aria-selected="true"]')?.scrollIntoView?.({ block: 'nearest' }) }, [idx])
  let last = null
  return (
    <DialogLayer onClose={onClose}>
      <div className="mx mx-portal" data-theme={theme}>
        <div className="mx-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}>
          <div className="mx-cmdk" role="dialog" aria-modal="true" aria-label="Command palette" data-testid="palette">
            <input autoFocus placeholder="Jump to a page or run a command..." aria-label="Command" role="combobox" aria-expanded="true" aria-controls="mx-cmdlist"
              value={q} onChange={e => { setQ(e.target.value); setIdx(0) }} onKeyDown={onKey} data-testid="palette-input" />
            <ul id="mx-cmdlist" role="listbox">
              {shown.map((r, i) => {
                const head = r.group !== last ? <li key={`g-${r.group}`} className="mx-grp" role="presentation">{r.group}</li> : null
                last = r.group
                return (
                  <React.Fragment key={`${r.group}-${r.label}-${i}`}>
                    {head}
                    <li role="option" aria-selected={i === idx} onClick={() => run(r)} onMouseMove={() => setIdx(i)} data-testid="palette-row" data-to={r.to || ''}>
                      <Icon name={r.icon} size={16} />{r.label}<small>{r.run ? r.hint || '' : 'Go'}</small>
                    </li>
                  </React.Fragment>
                )
              })}
              {!shown.length && <li className="mx-grp" role="presentation">No matches</li>}
            </ul>
          </div>
        </div>
      </div>
    </DialogLayer>
  )
}

// ---- workspace / department switcher (existing workspace data; switching is the classic switcher's own navigation) ----
function WorkspaceSwitch({ current, workspaces, onSwitch, canManage, local, accountArea }) {
  const [open, setOpen] = useState(false)
  const box = useRef(null)
  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = e => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away); document.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('keydown', esc) }
  }, [open])
  const list = Array.isArray(workspaces) ? workspaces : []
  const cur = current && list.find(w => w.id === current.id)
  const name = (current && (current.name || cur?.name || current.id)) || (accountArea ? 'Organization' : 'Default')
  const dept = (cur && cur.department_name) || (current && current.department_name) || ''
  const sub = accountArea && !current ? 'Admin console' : dept ? `Department: ${dept}` : (list.length > 1 || onSwitch ? 'Workspace' : 'One workspace')
  const body = (
    <>
      <span className="mx-av" aria-hidden="true">{String(name)[0].toUpperCase()}</span>
      <span className="mx-t"><b>{name}</b><small>{sub}</small></span>
      {onSwitch && <span className="mx-chev"><Icon name="down" size={14} /></span>}
    </>
  )
  if (!onSwitch) return <div className="mx-ws" data-testid="modern-workspace" title={`${name}. ${sub}`}>{body}</div>
  return (
    <div className="mx-wswrap" ref={box}>
      <button type="button" className="mx-ws" aria-haspopup="menu" aria-expanded={open} title="Switch workspace" data-testid="modern-workspace" onClick={() => setOpen(o => !o)}>{body}</button>
      {open && (
        <div className="mx-pop" role="menu" data-testid="modern-workspace-menu">
          <div className="mx-ph">Workspaces</div>
          {list.map(w => (
            <button key={w.id} type="button" role="menuitem" className="mx-pi" aria-current={!!current && w.id === current.id} data-testid={`mx-switch-${w.id}`}
              onClick={() => { setOpen(false); if (!current || w.id !== current.id) onSwitch(w.id) }}>
              <span className="mx-av" style={{ width: 22, height: 22, fontSize: 11 }}>{String(w.name || w.id)[0].toUpperCase()}</span>
              <span>{w.name || w.id}{w.department_name ? ` · ${w.department_name}` : ''}</span>
              {w.ws_role && <small>{w.ws_role}</small>}
            </button>
          ))}
          {!list.length && <div className="mx-ph">No workspace</div>}
          {canManage && (
            <>
              <hr />
              {local && <Link to="/account/workspaces?new=1" role="menuitem" className="mx-pi" onClick={() => setOpen(false)}>New workspace</Link>}
              <Link to="/account/workspaces" role="menuitem" className="mx-pi" onClick={() => setOpen(false)}>Manage workspaces</Link>
            </>
          )}
        </div>
      )}
    </div>
  )
}

export function UserMenu({ user, notices, mode, initialOpen = false }) {
  const [open, setOpen] = useState(initialOpen)
  const box = useRef(null)
  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = e => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away); document.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('keydown', esc) }
  }, [open])
  const list = notices || []
  const who = `${user?.username || 'user'}${user?.role && user.role !== user.username ? ` (${user.role})` : ''}`
  return (
    <div className="mx-um" ref={box}>
      <button type="button" className="mx-usr" data-testid="user-menu" aria-haspopup="menu" aria-expanded={open} aria-label={`Account menu: ${who}${list.length ? `, ${list.length} notice${list.length > 1 ? 's' : ''}` : ''}`} onClick={() => setOpen(o => !o)}>
        <span className="mx-av">{(user?.username || 'U')[0].toUpperCase()}</span>
        <span className="mx-hide-sm">{user?.username || 'user'}</span>
      </button>
      {open && (
        <div className="mx-pop" role="menu">
          <div className="mx-ph">{who}</div>
          <div className="mx-ph" id="mx-iface-label" style={{ paddingBottom: 2 }}>Interface</div>
          <div className="mx-seg" role="group" aria-labelledby="mx-iface-label" data-testid="ui-mode-switch">
            <button type="button" aria-pressed={mode === 'modern'} data-testid="ui-mode-modern" onClick={() => setUiMode('modern')}>Modern</button>
            <button type="button" aria-pressed={mode === 'classic'} data-testid="ui-mode-classic" onClick={() => setUiMode('classic')}>Classic UI</button>
          </div>
          {list.map(n => <Link key={n.id || n.text} to={n.to} role="menuitem" className="mx-pi" data-testid="notice" onClick={() => setOpen(false)} style={{ color: 'var(--warn)' }}>{n.text}</Link>)}
          <hr />
          <Link to="/profile" role="menuitem" className="mx-pi" data-testid="menu-profile" onClick={() => setOpen(false)}>Profile</Link>
          <button type="button" role="menuitem" className="mx-pi" onClick={() => { clearAuth(); window.location.reload() }}>Sign out</button>
        </div>
      )}
    </div>
  )
}

// ---- the sidebar tree ----
// Up/Down/Home/End move focus between the submenu headers of the Account console (Enter/Space toggle: they are buttons).
function moveAmongSubheads(e) {
  const heads = [...e.currentTarget.closest('.mx-navtree').querySelectorAll('[data-mx-sghead]')]
  const to = headerFocusTarget(e.key, heads.indexOf(e.currentTarget), heads.length)
  if (to >= 0 && heads[to]) { e.preventDefault(); heads[to].focus() }
}

function NavTree({ groups, pathname, debugOn, incidentBadge, rail, onNavigate, showFly, hideFly }) {
  const navigate = useNavigate()
  const cur = useMemo(() => currentOf(groups, pathname, debugOn), [groups, pathname, debugOn])
  const [saved, setSaved] = useState(() => lsGet(NAV_KEY, {}))
  const inAccount = cur.item === 'account'
  const save = (k, v) => setSaved(s => { const n = { ...s, [k]: v }; lsSet(NAV_KEY, n); return n })
  // navigating into an item with tabs opens it; into a group opens the group
  useEffect(() => {
    if (!cur.item) return
    const g = groups.find(x => x.items.some(i => i.key === cur.item))
    const it = g && g.items.find(i => i.key === cur.item)
    setSaved(s => {
      const n = { ...s }
      if (g && n[`g-${g.id}`] === false) n[`g-${g.id}`] = true
      if (it && it.kids.length && n[`i-${it.key}`] !== true) n[`i-${it.key}`] = true
      // navigating INTO a submenu opens it (the viewer may collapse it afterwards)
      const kid = it && cur.kid && it.kids.find(k => k.to === cur.kid)
      if (kid && kid.group && n[`sg-${it.key}-${kid.group}`] !== true) n[`sg-${it.key}-${kid.group}`] = true
      return n
    })
  }, [cur.item, cur.kid, groups])
  return (
    <div className="mx-navtree" data-testid="modern-nav">
      {groups.map(g => {
        const holds = g.items.some(i => i.key === cur.item)
        // inside the Account console the other groups start folded (the console's own submenus need the room); the viewer's choice still wins
        const open = holds || (saved[`g-${g.id}`] === undefined ? !inAccount : saved[`g-${g.id}`] !== false)
        return (
          <div key={g.id} className="mx-navgrp" data-testid={`nav-group-${g.id}`}>
            <h6 style={{ margin: 0 }}>
              <button type="button" className="mx-ghead" aria-expanded={open} aria-controls={`mx-g-${g.id}`} onClick={() => save(`g-${g.id}`, !open)}>
                <span>{g.label}</span>
              </button>
            </h6>
            <div className="mx-coll g" id={`mx-g-${g.id}`} data-open={String(open)}><div>
              <ul className="mx-navlist">
                {g.items.map(i => {
                  const isCur = cur.item === i.key
                  const kidCur = isCur && !!cur.kid
                  const iOpen = i.kids.length > 0 && (saved[`i-${i.key}`] === true || isCur)
                  const href = navTarget(i, debugOn)
                  const label = i.label
                  const badge = i.key === 'incidents' && incidentBadge ? <span className="mx-badge bad" data-testid="incidents-badge" title="Unresolved incidents (the detector is on)">{incidentBadge}</span> : null
                  return (
                    <li key={i.key} className={`mx-navitem${iOpen ? ' open' : ''}`}>
                      <div className="mx-navrow" onMouseEnter={(e) => showFly(i, g, e.currentTarget)} onMouseLeave={hideFly}
                        onFocus={(e) => showFly(i, g, e.currentTarget)} onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) hideFly() }}>
                        {i.disabled ? (
                          <span role="link" tabIndex={0} className="mx-nav" aria-disabled="true" title={i.reason} data-testid={`mx-nav-${i.key}`}><Icon name={i.icon} /><span className="mx-tx">{label}</span></span>
                        ) : (
                          <Link to={href} className={`mx-nav${i.kids.length ? ' has-kids' : ''}${kidCur ? ' anc' : ''}`} aria-current={isCur && !kidCur ? 'page' : undefined} aria-label={rail ? label : undefined}
                            title={i.title} data-testid={`mx-nav-${i.key}`}
                            onClick={() => { if (i.kids.length) save(`i-${i.key}`, true); onNavigate() }}>
                            <Icon name={i.icon} /><span className="mx-tx">{label}</span>{badge}
                          </Link>
                        )}
                        {i.kids.length > 0 && !i.disabled && (
                          <button type="button" className="mx-twist" aria-expanded={iOpen} aria-controls={`mx-sub-${i.key}`} aria-label={`${iOpen ? 'Collapse' : 'Expand'} ${label}`}
                            onClick={() => save(`i-${i.key}`, !iOpen)}><Icon name="right" size={14} /></button>
                        )}
                      </div>
                      {i.kids.length > 0 && !i.disabled && (
                        <div className="mx-coll sub" id={`mx-sub-${i.key}`} data-open={String(iOpen)}><div>
                          <ul className="mx-navlist mx-sublist">
                            {kidRuns(i.kids).map(run => {
                              const kidLi = (k) => (
                                <li key={k.to}><Link to={navTarget(k, debugOn)} className="mx-nav child" aria-current={cur.kid === k.to ? 'page' : undefined} onClick={onNavigate} data-testid={`mx-kid-${i.key}`}><span className="mx-tx">{k.label}</span></Link></li>
                              )
                              if (!run.group) return run.kids.map(kidLi)
                              const sgKey = `sg-${i.key}-${run.group}`
                              const sgId = `mx-sg-${i.key}-${run.group.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`
                              const sgOpen = subgroupOpen(saved[sgKey], run.kids.some(k => k.to === cur.kid))
                              return (
                                <li key={sgKey} className="mx-subgrp" data-testid={`mx-subgroup-${i.key}`} data-open={String(sgOpen)}>
                                  <button type="button" className={`mx-sghead${run.kids.some(k => k.to === cur.kid) ? ' holds' : ''}`} aria-expanded={sgOpen} aria-controls={sgId} data-mx-sghead="1"
                                    onKeyDown={moveAmongSubheads} onClick={() => { if (run.to) { save(sgKey, true); navigate(run.to); onNavigate() } else save(sgKey, !sgOpen) }}>
                                    <span className="mx-cv"><Icon name="down" size={12} /></span><span>{run.group}</span><span className="mx-sgn">{run.kids.length}</span>
                                  </button>
                                  <div className="mx-coll sg" id={sgId} data-open={String(sgOpen)}><div>
                                    <ul className="mx-navlist mx-sublist2">{run.kids.map(kidLi)}</ul>
                                  </div></div>
                                </li>
                              )
                            })}
                          </ul>
                        </div></div>
                      )}
                    </li>
                  )
                })}
              </ul>
            </div></div>
          </div>
        )
      })}
    </div>
  )
}

const Chev = () => <Icon name="right" size={14} />

/**
 * The modern frame. Same props as the classic shells (AppShell: area, areas, nav, topBar; Layout: legacy). The content area renders
 * the existing page components unchanged.
 */
export default function ModernShell({ area = 'workspace', areas, nav, topBar, legacy = false, children }) {
  const location = useLocation()
  const navigate = useNavigate()
  const ctx = useStore(s => s.catalogContext)
  const user = useStore(s => s.user)
  const workspaces = useStore(s => s.workspaces)
  const catalogNodes = useStore(s => s.catalogNodes)
  const trail = useStore(s => s.explorerTrail)
  const sources = useStore(s => s.sources)
  const excluded = useExcludedMap()
  const mode = useUiMode()
  const [theme, toggleTheme] = useTheme()
  const [collapsed, setCollapsed] = useState(() => lsGet(SB_KEY, false) === true)
  const [drawer, setDrawer] = useState(false)
  const [palette, setPalette] = useState(false)
  const [fly, setFly] = useState(null)
  const flyTimer = useRef(0)
  const appRef = useRef(null)
  const sbw = useSidebarWidth(248, appRef)
  const debugOn = debugOnFrom(sources) === true
  const incidentBadge = useIncidentBadge()
  const tb = (topBar && topBar.props) || {}

  // the groups: role-based views narrow and order them only when the server says it applies (useNavGroups)
  const { built, groups } = useNavGroups({ legacy, area, areas, nav, workspace: tb.workspace })
  const rows = useMemo(() => paletteRows(groups, built.also), [groups, built])
  // the gear on the workspace card opens the Workspace section of the Admin area, when this person has one
  const gearTo = useMemo(() => {
    const all = groups.flatMap(g => g.items)
    const own = all.find(i => i.key === 'settings')   // a workspace admin without the console: the one Workspace settings row
    if (own) return own.to
    const host = all.find(i => i.kids.some(k => k.key === 'settings'))
    const k = host && host.kids.find(x => x.key === 'settings')
    if (k) return k.to
    const tab = all.flatMap(i => i.kids.flatMap(x => x.tabs || [])).find(t => t.label === 'Workspace settings')   // a tab of the console's Workspaces row
    return tab ? tab.to : null
  }, [groups])
  const rail = collapsed && wide()

  // current workspace (the classic top bar's own value; the Account console has none: the remembered or first one is its home)
  const wsTab = (areas || []).find(a => a.id === 'workspace')
  const current = tb.workspace || null
  const homeWs = !current && wsTab && parseWsPath(wsTab.to) ? (workspaces || []).find(w => w.id === (rememberedWorkspace() || parseWsPath(wsTab.to).ws)) : null

  const crumbs = useMemo(() => {
    if (tb.breadcrumbs) return tb.breadcrumbs
    const nodeId = location.pathname.startsWith('/context-catalog/') ? location.pathname.slice('/context-catalog/'.length).split('/')[0] : null
    return breadcrumbs(location.pathname, nodeId ? (trail && trail.id === nodeId ? trail.path : nodePath(nodeId, catalogNodes)) : null)
  }, [tb.breadcrumbs, location.pathname, trail, catalogNodes])

  useEffect(() => { setDrawer(false); setFly(null) }, [location.pathname])
  useEffect(() => {
    const on = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); setPalette(p => !p); return }
      if (e.key === '[' && !e.ctrlKey && !e.metaKey && !e.altKey && !/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName || '') && !e.target.isContentEditable && !palette && wide()) {
        e.preventDefault(); setCollapsed(c => { lsSet(SB_KEY, !c); return !c }); setFly(null)
      }
      if (e.key === 'Escape') { setDrawer(false); setFly(null) }
    }
    window.addEventListener('keydown', on)
    return () => window.removeEventListener('keydown', on)
  }, [palette])

  const showFly = useCallback((item, group, el) => {
    if (!collapsed || !wide()) return
    clearTimeout(flyTimer.current)
    const r = el.getBoundingClientRect()
    const sb = el.closest('.mx-sidebar').getBoundingClientRect()
    const est = item.kids ? item.kids.length * 34 + kidRuns(item.kids).filter(x => x.group).length * 30 + 52 : 36   // a tall flyout (the Account console) slides up to fit
    setFly({ item, group, top: Math.max(8, Math.min(r.top, window.innerHeight - est - 8)), left: sb.right + 6 })
  }, [collapsed])
  const hideFly = useCallback(() => { clearTimeout(flyTimer.current); flyTimer.current = setTimeout(() => setFly(null), 140) }, [])

  const toggleCollapse = () => { setCollapsed(c => { lsSet(SB_KEY, !c); return !c }); setFly(null) }
  // the palette lists pages and catalog nodes only: the interface switch, the theme and the collapse each have a button already
  const actions = []
  const kids = (React.Children.toArray(children) || []).filter(c => !(c && c.type && c.type.modernSkip))
  const accountArea = area === 'account'
  const wsCur = current || (homeWs ? { id: homeWs.id, name: homeWs.name } : null)

  return (
    <div className="mx" data-theme={theme} data-testid="modern-shell">
      <SkipLink />
      <div ref={appRef} className={`mx-app${collapsed ? ' collapsed' : ''}${drawer ? ' drawer-open' : ''}`}>
        <nav className="mx-sidebar" aria-label="Main" data-testid={`shell-${area}`}>
          <div className="mx-brand">
            <span className="mx-logo"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 7.5 12 4l7 3.5-7 3.5zM5 12l7 3.5 7-3.5M5 16.5 12 20l7-3.5" /></svg></span>
            <div><b>AgentQila</b><small>{accountArea ? 'Admin console' : 'AI control plane'}</small></div>
          </div>
          {(() => {
            // the workspace card (and its settings gear) stays only with the flat menu: the scope tree does the switching
            const flat = <><div className="mx-wsrow">
<WorkspaceSwitch current={wsCur} workspaces={workspaces} onSwitch={tb.onSwitch} canManage={tb.canManage} local={tb.local} accountArea={accountArea} />
{gearTo && <Link to={gearTo} className="mx-gear" aria-label="Workspace settings" title="Workspace settings" data-testid="mx-ws-gear" onClick={() => { setDrawer(false); setFly(null) }}><Icon name="sliders" size={16} /></Link>}
</div><NavTree groups={groups} pathname={location.pathname} debugOn={debugOn} incidentBadge={incidentBadge} rail={rail} onNavigate={() => { setDrawer(false); setFly(null) }} showFly={showFly} hideFly={hideFly} /></>
            if (rail || legacy) return flat   // the icon rail and the legacy local shell keep the flat menu
            const sharedPaths = !!parseWsPath(location.pathname) || !!(wsTab && parseWsPath(wsTab.to))
            return <ScopeSidebar area={area} groups={groups} pathname={location.pathname} debugOn={debugOn} incidentBadge={incidentBadge} sharedPaths={sharedPaths} backTo={wsTab && wsTab.to} adminTo={((areas || []).find(a => a.id === 'account') || {}).to} onNavigate={() => { setDrawer(false); setFly(null) }} fallback={flat} />
          })()}
          <div className="mx-sbfoot">
            <div className="mx-live" data-testid="sidebar-live"><span className="mx-dark mx-lt mx-live-chip"><LiveUpdates glow compact={collapsed} /></span></div>
            <VersionLine />
            <button type="button" className={`mx-nav${collapsed ? ' expander' : ''}`} id="mx-collapse" aria-keyshortcuts="[" aria-pressed={collapsed}
              aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'} title={collapsed ? undefined : 'Collapse sidebar ([)'} onClick={toggleCollapse}
              onMouseEnter={(e) => showFly({ tip: collapsed ? 'Expand sidebar' : 'Collapse sidebar', key: '__collapse' }, null, e.currentTarget)} onMouseLeave={hideFly}>
              <Icon name={collapsed ? 'right' : 'panel'} /><span className="mx-lbl">Collapse</span>
            </button>
          </div>
          {fly && collapsed && (
            <div className={`mx-fly${fly.item.tip || !fly.item.kids.length ? ' tip' : ''}`} style={{ left: fly.left, top: fly.top }} role={fly.item.kids?.length ? 'group' : undefined} aria-label={fly.item.kids?.length ? `${fly.item.label} pages` : undefined}
              aria-hidden={fly.item.kids?.length ? undefined : 'true'} data-testid="mx-fly"
              onMouseEnter={() => clearTimeout(flyTimer.current)} onMouseLeave={hideFly}>
              {fly.item.tip ? <><span>{fly.item.tip}</span><kbd>[</kbd></> : !fly.item.kids.length ? <span>{fly.item.label}</span> : (
                <>
                  <div className="mx-fh"><Link to={navTarget(fly.item, debugOn)} onClick={() => setFly(null)}>{fly.item.label}</Link></div>
                  <ul className="mx-fl">{kidRuns(fly.item.kids).map(run => (
                    <React.Fragment key={run.group || 'plain'}>
                      {run.group && <li className="mx-fgrp" role="presentation">{run.group}</li>}
                      {run.kids.map(k => <li key={k.to}><Link className="mx-fitem" to={k.to} aria-current={currentOf(groups, location.pathname, debugOn).kid === k.to ? 'page' : undefined} onClick={() => setFly(null)}><span className="mx-tx">{k.label}</span></Link></li>)}
                    </React.Fragment>
                  ))}</ul>
                </>
              )}
            </div>
          )}
        </nav>
        {!collapsed && <SidebarResizer {...sbw} edgeRef={appRef} />}
        <div className="mx-scrim" onClick={() => setDrawer(false)} />
        <div className="mx-main">
          <header className="mx-topbar" data-testid="top-bar">
            <div className="mx-tb1">
              <button type="button" className="mx-iconbtn mx-menubtn" aria-label="Open menu" data-testid="nav-menu-button" onClick={() => setDrawer(true)}><Icon name="menu" /></button>
              <nav className="mx-crumbs" aria-label="Breadcrumb">
                {(crumbs || []).map((c, i, a) => (
                  <React.Fragment key={`${c.to}-${i}`}>
                    {i < a.length - 1 ? <><Link to={c.to} className="hide-sm" title={(crumbKind(c, location.pathname) || {}).tip}>{(() => { const k = crumbKind(c, location.pathname); return k && String(k.kind).toLowerCase() !== String(c.label).toLowerCase() ? <small className="mx-crumb-kind">{k.kind}</small> : null })()}{c.label}</Link><span className="hide-sm" aria-hidden="true"><Chev /></span></> : <b aria-current="page">{c.label}</b>}
                  </React.Fragment>
                ))}
              </nav>
              <span className="mx-spacer" />
              <span className="mx-dark mx-lt mx-hide-sm" data-testid="top-bar-scope"><ScopeSelector orgLabel={tb.scope || undefined} compact /></span>
              <button type="button" className="mx-kbtn" aria-label="Search and jump to" aria-keyshortcuts="Control+K" data-testid="search-button" onClick={() => setPalette(true)}>
                <Icon name="search" size={16} /><span>Search or jump to</span><kbd>Ctrl K</kbd>
              </button>
              <button type="button" className="mx-iconbtn" id="mx-theme" data-testid="theme-toggle" aria-label={theme === 'light' ? 'Switch to the dark theme' : 'Switch to the light theme'} title="Toggle theme" onClick={toggleTheme}>
                <Icon name={theme === 'light' ? 'moon' : 'sun'} />
              </button>
              <AlertBell modern />
              <UserMenu user={tb.user || user} notices={tb.notices} mode={mode} />
            </div>
          </header>
          <main id={MAIN_ID} tabIndex={-1} className="mx-scroll">
            <div className="mx-content">
              <DebugBanner />
              <div className="mx-canvas" data-testid="modern-canvas">{kids}</div>
            </div>
          </main>
        </div>
      </div>
      <Toasts />
      {palette && <Palette rows={rows} actions={actions} nodes={catalogNodes} ws={current ? current.id : null} isAdmin={!!ctx && ctx.role === 'admin'} theme={theme} onClose={() => setPalette(false)} />}
    </div>
  )
}
