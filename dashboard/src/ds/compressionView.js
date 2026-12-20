// View model of the Compression & efficiency page. Stage figures come from /api/overview graph nodes (the pipeline step
// data behind the Overview diagram); per-agent savings from /api/compression-breakdown. Nothing is derived that the
// server did not record: an idle stage says why ('nothing eligible', 'off') instead of showing a zero as a result.
const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const arr = (x) => (Array.isArray(x) ? x : [])

export const STAGE_IDS = ['json_toon', 'html_extract', 'log_collapse', 'bm25_select', 'dictionary', 'dedup', 'compiler']

const STATE_TEXT = {
  ran: 'ran', nothing_eligible: 'ran, nothing eligible', off: 'off', none: 'no steps recorded',
}

/** One row per compression stage, in pipeline order. share = % of all tokens the stages saved. */
export function stageRows(nodes) {
  const byId = new Map(arr(nodes).map((n) => [n.id, n]))
  const rows = STAGE_IDS.map((id) => byId.get(id)).filter(Boolean).map((n) => {
    const state = n.state || (n.ran ? 'ran' : 'none')
    const saved = fin(n.tokens_saved) ? n.tokens_saved : 0
    const idle = !n.acted
    let action = null
    if (state === 'off') action = { label: `Enable ${n.label}`, to: '/settings', hint: n.enable || '' }
    else if (idle && (n.ran || 0) > 0) action = { label: 'Review runs where it did not act', to: '/runs', hint: '' }
    return { id: n.id, label: n.label, ran: n.ran || 0, acted: n.acted || 0, errors: n.errors || 0, tokens: saved, usd: n.usd_saved || 0,
      state, stateText: STATE_TEXT[state] || state, idle, share: 0, action }
  })
  const total = rows.reduce((s, r) => s + r.tokens, 0)
  for (const r of rows) r.share = total ? Math.round((r.tokens / total) * 100) : 0
  return rows
}

/** Headline figures from the Overview `compression` object. pct = share of uncompressed input removed. */
export function totals(comp) {
  const c = comp || {}
  return { tokens: fin(c.tokens_saved) ? c.tokens_saved : 0, usd: fin(c.usd_saved) ? c.usd_saved : 0, pct: fin(c.pct_of_input) ? c.pct_of_input : 0,
    added: fin(c.tokens_added) ? c.tokens_added : 0, approx: (c.approx_requests || 0) > 0 }
}

export function agentRows(byAgent) {
  const rows = arr(byAgent).map((a) => ({ agent: a.agent_id || '(no agent id)', requests: a.requests || 0, tokens: a.tokens_saved || 0, usd: a.usd_saved || 0 }))
  const max = rows.reduce((m, r) => Math.max(m, r.tokens), 0)
  return rows.map((r) => ({ ...r, bar: max ? Math.round((r.tokens / max) * 100) : 0 }))
}

/** The guide of the page: what to do next. Idle stages with steps recorded are the lever. */
export function pageGuide(rows) {
  const idle = rows.filter((r) => r.idle && r.state !== 'none')
  const off = rows.filter((r) => r.state === 'off')
  if (off.length) return { watch: `${off.length} stage${off.length === 1 ? ' is' : 's are'} off`, healthy: false, action: { label: `Enable ${off[0].label}`, to: '/settings' } }
  if (idle.length) return { watch: `${idle.length} stage${idle.length === 1 ? '' : 's'} ran but never acted`, healthy: false, action: { label: 'Review runs where it did not act', to: '/runs' } }
  return { watch: 'a stage that stops acting', healthy: true, action: null }
}

// ── Wireframe completeness additions (2026-11-02) ─────────────────────────────────────────────────────────────

/** Requests a stage looked at and did not change (ran minus acted), stages with at least one, largest first. */
export function eligibleRows(rows) {
  return arr(rows).map((r) => ({ id: r.id, label: r.label, n: Math.max((r.ran || 0) - (r.acted || 0), 0) })).filter((r) => r.n > 0).sort((a, b) => b.n - a.n)
}

/** The three dictionary phrases that save the most characters, from GET /api/dictionary. */
export function dictionaryTop(d, n = 3) {
  return arr(d && d.entries).filter((e) => e && e.verbose && fin(e.chars_saved)).sort((a, b) => b.chars_saved - a.chars_saved).slice(0, n)
}

/** The compression bands of 'Did compression hurt quality?' (labels only: no scores are joined to a band yet). */
export const QUALITY_BANDS = ['Under 20% smaller', '20 to 40%', '40 to 60%', 'Over 60%']

// -- Run / session scope (2026-11-03) ---------------------------------------------------------------------------------
// GET /api/compression-scope: the same figures, summed in the backend from the runs' recorded rows. Nothing here adds up.

export const RUNS_LISTED = 50

/** The scoped answer as the page's models: headline totals, stage rows, agent rows, and the runs behind the figures. */
export function scopedView(d) {
  const x = d || {}
  const tok = (r) => (fin(r.tokens_saved) ? r.tokens_saved : 0)
  const top = arr(x.runs).reduce((m, r) => Math.max(m, tok(r)), 0)
  const runs = arr(x.runs).map((r) => ({
    id: r.run_id, to: `/runs/${r.run_id}`, title: r.title || '', client: r.client || '', started: r.started_at || '', subagents: r.subagents || 0,
    tokens: tok(r), added: fin(r.tokens_added) ? r.tokens_added : 0, usd: fin(r.usd_saved) ? r.usd_saved : 0, bar: top ? Math.round((tok(r) / top) * 100) : 0,
  }))
  return {
    totals: totals(x.compression), rows: stageRows(x.graph && x.graph.nodes), agents: agentRows(x.by_agent), runs,
    runCount: fin(x.run_count) ? x.run_count : runs.length, total: fin(x.runs_total) ? x.runs_total : runs.length,
    withoutSession: fin(x.without_session) ? x.without_session : 0,
  }
}

/** The sentence that says which runs the shown list covers (counts always stated). */
export function runsCapNote(shown, total) {
  const s = fin(shown) ? shown : 0; const t = fin(total) ? total : 0
  if (!t) return ''
  return s >= t ? `All ${t} run${t === 1 ? '' : 's'} behind these figures.` : `Showing the ${s} runs with the most tokens saved of ${t}; the figures above include all ${t}.`
}

/** Why a scoped read has no figures, in words: 404 means no run or Session ID of that id is visible to this user. */
export function scopeMissText(kind, err) {
  const what = kind === 'session' ? 'Session ID' : kind === 'runs' ? 'selected runs' : 'run'
  if (/not found|404/i.test(String(err || ''))) return `No ${what} with this id was found. It may not exist, or you may not have access to it.`
  return `Could not load compression for this ${what}: ${err}`
}
