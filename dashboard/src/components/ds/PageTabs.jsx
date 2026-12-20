import React, { useEffect } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { useStore } from '../../store'
import { useExcludedMap, excludedText } from '../../ds/capability'
import { ExcludedNotice } from './CapabilityGate'
import PageFrame, { InHubFrame } from './PageFrame'
import { activeTab, visibleTabs, tabFromLocation, tabHref, tabExcludedBy, LIMITED_REASON, nextTabId, tabSearch } from '../../ds/pageTabs'

/* A merged page's tab bar. Each tab's `element` is an existing page component, mounted UNCHANGED as the body of the open
   tab (its testids, sections and tooltips come with it); only the open tab is mounted, so nothing polls twice. The open tab
   lives in the URL (see ds/pageTabs.js: path, hash or query), per-tab capability and admin rules hide a tab, and a URL
   naming a tab a capability excludes shows the existing "Excluded by policy" notice.
   props: base (the page URL, workspace prefix included), tabs [{id, label, element, capability, adminOnly, orgWide, group}] (`group`,
   optional: a small label and a thin divider start each run of tabs with the same group; tabs without it render as before),
   mode ('path' | 'hash' | 'query'), defaultTab, testid, header (optional node above the bar: the story + action headline),
   heading (the hub's own <h1>, written literally at the call site: the screen then opens with the standard PageFrame card, the header
   below it and the open tab's page inside it), about (its one-line description), actions (its buttons),
   dropKeys (query parameters dropped when switching tabs: they only mean something on the tab being left). */
export default function PageTabs({ base, tabs, mode = 'path', defaultTab, testid = 'page-tabs', header = null, dropKeys = [], heading = null, about = null, actions = null }) {
  const location = useLocation()
  const navigate = useNavigate()
  const ctx = useStore((s) => s.catalogContext)
  const excluded = useExcludedMap()
  const requested = tabFromLocation({ mode, base, pathname: location.pathname, search: location.search, hash: location.hash })
  const def = defaultTab || (tabs[0] && tabs[0].id)
  const open = activeTab(tabs, requested, { excluded, ctx, defaultId: def })
  const shown = visibleTabs(tabs, { excluded, ctx })
  const go = (id) => navigate(tabHref({ mode, base, id, defaultId: def, search: tabSearch(location.search, dropKeys), hash: mode === 'hash' ? '' : location.hash }))

  // a URL that names an unknown or denied tab is rewritten to the tab that opened, so the address bar says what is shown
  useEffect(() => {
    // (a hash tab never rewrites: an unknown fragment such as an SSO landing or an anchor is not ours to remove)
    if (mode !== 'hash' && requested && open.id && open.id !== requested && (open.status === 'unknown' || open.status === 'denied')) {
      navigate(tabHref({ mode, base, id: open.id, defaultId: def, search: location.search, hash: mode === 'hash' ? '' : location.hash }), { replace: true })
    }
  }, [requested, open.id, open.status]) // eslint-disable-line react-hooks/exhaustive-deps

  // an anchor in the address (`/cost/agents#delegation`) scrolls into view once its tab is mounted, also after an in-app navigation
  useEffect(() => {
    const id = mode === 'hash' ? '' : String(location.hash || '').replace(/^#/, '')
    if (!id || typeof document === 'undefined') return
    const el = document.getElementById(id)
    if (el && el.scrollIntoView) el.scrollIntoView()
  }, [open.id, location.hash]) // eslint-disable-line react-hooks/exhaustive-deps

  const asked = tabs.find((t) => t.id === requested)
  const allGone = shown.length === 0 && tabs.length > 0
  const firstId = allGone ? tabExcludedBy(tabs[0], excluded) : ''
  const body = open.status === 'excluded'
    ? <ExcludedNotice what={asked ? asked.label : 'This tab'} text={excludedText(excluded, tabExcludedBy(asked, excluded))} />
    : allGone
      ? <ExcludedNotice what="This page" text={excludedText(excluded, firstId)} />
      : open.status === 'none' && shown.length
        ? <div className="p-4 rounded border border-white/10 text-sm text-gray-400" data-testid="pagetabs-limited" role="status">{LIMITED_REASON}</div>
        : (tabs.find((t) => t.id === open.id) || {}).element || null

  const tabId = (id) => `${testid}-tab-${id}`
  const panelId = `${testid}-panel`
  // Arrow keys move between the tabs that can be opened (roving tabindex); Home and End jump to the first and last.
  const onKey = (e) => {
    const ids = shown.filter((t) => !t.disabled).map((t) => t.id)
    const to = nextTabId(ids, open.id, e.key)
    if (!to || !ids.length) return
    e.preventDefault()
    go(to)
    const el = document.getElementById(tabId(to))
    if (el) el.focus()
  }
  const focusable = shown.find((t) => t.id === open.id) ? open.id : (shown.find((t) => !t.disabled) || {}).id

  const screen = (
    <div className="space-y-3" data-testid={testid}>
      {header}
      <div role="tablist" aria-label="Sections of this page" className="cc-tabs" onKeyDown={onKey}>
        {shown.map((t, i) => (
          <React.Fragment key={t.id}>
          {t.group && (i === 0 || shown[i - 1].group !== t.group) ? (
            <span className={`flex items-center gap-1 ${i ? 'ml-2 pl-3 border-l border-white/20' : ''}`} data-testid={`pagetabs-group-${t.group}`} role="presentation">
              <span className="cc-text-meta uppercase tracking-wider text-gray-500">{t.group}</span>
            </span>) : null}
          <button id={tabId(t.id)} type="button" role="tab" data-testid={`pagetab-${t.id}`} aria-selected={open.id === t.id}
            aria-controls={panelId} aria-disabled={t.disabled || undefined} aria-describedby={t.disabled ? `${tabId(t.id)}-why` : undefined}
            tabIndex={t.id === focusable ? 0 : -1} title={t.disabled ? t.reason : undefined} onClick={() => { if (!t.disabled) go(t.id) }}
            className={`cc-tab${open.id === t.id ? ' on' : ''}${t.disabled ? ' off' : ''}`}>
            {t.label}
            {t.disabled ? <span id={`${tabId(t.id)}-why`} className="sr-only">{`: ${t.reason}`}</span> : null}
          </button>
          </React.Fragment>
        ))}
      </div>
      <div role="tabpanel" id={panelId} aria-labelledby={open.id ? tabId(open.id) : undefined} data-testid={`pagetab-body-${open.id || 'none'}`}>{body}</div>
    </div>
  )
  if (!heading) return screen
  return <PageFrame heading={heading} about={about} actions={actions} testid={`${testid}-frame`}><InHubFrame.Provider value>{screen}</InHubFrame.Provider></PageFrame>
}
