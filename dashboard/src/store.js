import { create } from 'zustand'

export const useStore = create((set, get) => ({
  // Auth
  user: null,
  setUser: (v) => set({ user: v }),
  // the registered action ids the signed-in role holds (GET /api/auth/permissions: the Rust core's answer); null until loaded
  permissions: null,
  setPermissions: (v) => set({ permissions: Array.isArray(v) ? v : null }),

  // C3 shell: the catalog context (mode, role, org_wide), the explorer nodes the user may see, and the scope epoch
  // (bumped on every scope change: the routed page remounts and the live stream reconnects)
  catalogContext: null,
  setCatalogContext: (v) => set({ catalogContext: v }),
  // Role-based views (shared mode, flag on): the person's view from GET /api/me/view (null until read, or when the flag is off), and
  // whether their access changed since (the "Your access changed" notice).
  roleView: null,
  setRoleView: (v) => set({ roleView: v && typeof v === 'object' ? v : null }),
  roleViewLoaded: false,  // the first read was tried (answered or failed): the landing redirect waits for it
  setRoleViewLoaded: (v) => set({ roleViewLoaded: !!v }),
  accessChanged: false,
  setAccessChanged: (v) => set({ accessChanged: !!v }),
  catalogNodes: [],
  setCatalogNodes: (v) => set({ catalogNodes: Array.isArray(v) ? v : [] }),
  scopeEpoch: 0,
  setScopeEpoch: (v) => set({ scopeEpoch: v }),

  // C3 R2 workspaces (shared mode): my workspaces from GET /api/workspaces (null: not read, or the server has none,
  // and the shell stays as R1), the open workspace's summary, a bump to re-read either, the name a detail page gives
  // its breadcrumb, and a bump after a token change (the top bar re-reads the expiry notice).
  workspaces: null,
  setWorkspaces: (v) => set({ workspaces: Array.isArray(v) ? v : null }),
  workspacesVersion: 0,
  reloadWorkspaces: () => set(s => ({ workspacesVersion: s.workspacesVersion + 1 })),
  workspaceSummary: null,
  setWorkspaceSummary: (v) => set({ workspaceSummary: v }),
  // The explorer's open asset ({id, path: [{id, name, kind}] ending in the asset}): its breadcrumb trail, which the
  // tree's nodes cannot give.
  explorerTrail: null,
  setExplorerTrail: (v) => set({ explorerTrail: v || null }),
  crumbName: null,
  setCrumbName: (v) => set({ crumbName: v || null }),
  // The name of a child under the detail (a namespace under its catalog) for the Account console breadcrumbs.
  crumbChild: null,
  setCrumbChild: (v) => set({ crumbChild: v || null }),
  tokensVersion: 0,
  bumpTokens: () => set(s => ({ tokensVersion: s.tokensVersion + 1 })),

  // Data sources (GET /api/sources): the last answer ({sources, warnings, chip, ...}) and the note when it could not be read.
  // The header chip polls it; the Settings panel and the "No data available" notes read it.
  sources: null,
  sourcesError: '',
  setSources: (v, err = '') => set({ sources: v && typeof v === 'object' ? v : null, sourcesError: err }),

  // Connection
  connected: false,
  everConnected: false,   // the live stream was up at least once: a drop then reads 'reconnecting', not 'disconnected'
  setConnected: (v) => set(s => ({ connected: v, everConnected: s.everConnected || !!v })),

  // Time range
  timeRange: '24h',
  setTimeRange: (v) => set({ timeRange: v }),

  // Stats
  stats: null,
  setStats: (v) => set({ stats: v }),

  // Spans
  spans: [],
  setSpans: (v) => set({ spans: v }),
  selectedSpanId: null,
  setSelectedSpanId: (v) => set({ selectedSpanId: v }),

  // Span-level data
  selectedSpanCalls: [],
  setSelectedSpanCalls: (v) => set({ selectedSpanCalls: v }),
  spanMessages: [],
  setSpanMessages: (v) => set({ spanMessages: v }),

  // Budget
  budgetGlobal: null,
  setBudgetGlobal: (v) => set({ budgetGlobal: v }),
  spanBudget: null,
  setSpanBudget: (v) => set({ spanBudget: v }),

  // Safety / Audit
  safetyData: null,
  setSafetyData: (v) => set({ safetyData: v }),
  auditLog: [],
  setAuditLog: (v) => set({ auditLog: v }),

  // Search
  searchQuery: '',
  setSearchQuery: (v) => set({ searchQuery: v }),

  // Event counter. `eventCount` increments on every single SSE push (one
  // per telemetry packet — with real traffic that's several per API call,
  // many times a second). Pages that refetch data on this changing used to
  // depend on `eventCount` directly, which meant a refetch storm under
  // real load (confirmed: 100K+ pushes in one session) — the whole
  // dashboard felt sluggish even though each individual query was fast.
  // `debouncedEventCount` collapses a burst into one update ~1s after
  // traffic quiets down; pages should depend on THIS, not `eventCount`,
  // for anything that triggers a network refetch. `eventCount` itself
  // stays instant for UI that just wants "something happened" (e.g. a
  // connection pulse), not for data fetching.
  //
  // The debounce also has a max wait: under sustained traffic (events
  // arriving more often than every second, e.g. one batch per 0.5 s) a pure
  // trailing debounce would never fire and pages would never refresh.
  eventCount: 0,
  debouncedEventCount: 0,
  _debounceTimer: null,
  _debounceFirstAt: 0,
  incrementEventCount: (n = 1) => get().ingestLiveEvents(null, n),

  // Live events
  liveEvents: [],
  addLiveEvent: (evt) => get().ingestLiveEvents([evt]),
  // One store update for a whole SSE message (single event or a server
  // batch): prepend newest-first to the capped live feed and bump the
  // counters by N, instead of 2 renders per event.
  ingestLiveEvents: (events, count) => set((s) => {
    const n = count ?? (events ? events.length : 0)
    if (!n) return {}
    const now = Date.now()
    const firstAt = s._debounceTimer ? s._debounceFirstAt : now
    if (s._debounceTimer) clearTimeout(s._debounceTimer)
    const flush = () => set(s2 => ({ debouncedEventCount: s2.eventCount, _debounceTimer: null }))
    const timer = setTimeout(flush, now - firstAt >= 3000 ? 0 : 1000)
    const patch = { eventCount: s.eventCount + n, _debounceTimer: timer, _debounceFirstAt: firstAt }
    if (events && events.length) {
      patch.liveEvents = [...events.slice(-100).reverse(), ...s.liveEvents].slice(0, 100)
    }
    return patch
  }),

  // A/B
  abTests: [],
  setAbTests: (v) => set({ abTests: v }),
  liveAb: { running: false, testId: null, A: [], B: [] },
  setLiveAb: (v) => set({ liveAb: v }),
  updateLiveAb: (evt) => set((s) => {
    const cur = s.liveAb
    if (evt.type === 'ab_start') return { liveAb: { running: true, testId: evt.test_id, A: [], B: [] } }
    if (evt.type === 'ab_complete') return { liveAb: { ...cur, running: false } }
    if (evt.type === 'ab_event') {
      const side = evt.variant === 'A' ? 'A' : 'B'
      return { liveAb: { ...cur, [side]: [...cur[side], evt] } }
    }
    return {}
  }),

  // Agents
  agents: [],
  setAgents: (v) => set({ agents: v }),

  // Guardrails config
  guardrailsConfig: null,
  setGuardrailsConfig: (v) => set({ guardrailsConfig: v }),

  // Breakpoints
  breakpoints: [],
  setBreakpoints: (v) => set({ breakpoints: v }),
  activeBreakpoint: null,
  setActiveBreakpoint: (v) => set({ activeBreakpoint: v }),
  breakpointEvents: [],
  setBreakpointEvents: (v) => set({ breakpointEvents: v }),
  addBreakpointEvent: (evt) => set((s) => ({
    breakpointEvents: [evt, ...s.breakpointEvents].slice(0, 200)
  })),

  // Viewing mode
  viewMode: 'normal',  // 'secured', 'normal', 'debug'
  setViewMode: (v) => set({ viewMode: v }),
}))
