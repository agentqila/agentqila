/* Plan panel (pure, no React): the words for the stored plan snapshots of one run and its sub-agents
   (GET /api/runs/{id}/plan). Counts only, never plan text. "Not recorded" is not "no plan": the proxy recorder may be
   off, so a missing plan says the plan was not recorded. */

export const NOT_RECORDED_TEXT = 'plan not recorded for this run'
export const MATCH_HINT = 'items are matched by position, so a reordered list can read as a re-plan'

const arr = x => (Array.isArray(x) ? x : [])
const num = v => { const n = Number(v); return Number.isFinite(n) ? n : 0 }

/** The last progress snapshot (a todo or steps list that has items); proposed plans have no statuses. */
export function lastProgress(snapshots) {
  const s = arr(snapshots).filter(x => x && x.kind !== 'proposed' && num(x.items) > 0)
  return s.length ? s[s.length - 1] : null
}

/** '5 items · 2 done · 1 in progress · re-planned 2×'. Zero parts are left out (items and done always shown). A run
 *  with only proposed plans: '1 proposed plan'. Not recorded: NOT_RECORDED_TEXT. */
export function planLine(body) {
  if (!body || !body.recorded) return NOT_RECORDED_TEXT
  const m = body.metrics || {}
  const last = lastProgress(body.snapshots)
  const parts = []
  if (last) {
    const items = num(last.items)
    parts.push(`${items} item${items === 1 ? '' : 's'}`)
    parts.push(`${num(last.completed)} done`)
    if (num(last.in_progress)) parts.push(`${num(last.in_progress)} in progress`)
  } else if (num(m.proposed_plans)) {
    parts.push(`${num(m.proposed_plans)} proposed plan${num(m.proposed_plans) === 1 ? '' : 's'}`)
  } else {
    parts.push('plan recorded, no items')
  }
  if (num(m.replans)) parts.push(`re-planned ${num(m.replans)}×`)
  return parts.join(' · ')
}

/** The headline's plan clause: 'plan 3/5 done', the not-recorded text, or '' for a proposed plan only. */
export function planClause(body) {
  if (!body) return ''
  if (!body.recorded) return NOT_RECORDED_TEXT
  const last = lastProgress(body.snapshots)
  return last ? `plan ${num(last.completed)}/${num(last.items)} done` : ''
}

const DIVERGENCE = {
  no_plan: 'no plan',
  abandoned: 'plan abandoned',
  stuck: 'stuck on one item',
  ran_past_plan: 'ran past the finished plan',
  replan_churn: 'frequent re-planning',
}

/** One finding: 'stuck on one item: <detail>' (detail is numbers and fixed words from the server). */
export function divergenceText(d) {
  const name = DIVERGENCE[d && d.code] || String((d && d.code) || 'finding')
  return d && d.detail ? `${name}: ${d.detail}` : name
}

/** Rows for the panel: the run, then each sub-agent that recorded a plan (the others are one count). */
export function panelRows(body) {
  if (!body || body.available === false) return { rows: [], unrecorded: 0 }
  const all = [body, ...arr(body.agents)]
  const rows = all.filter(b => b.recorded).map(b => ({
    run_id: b.run_id, label: b.parent_run_id ? (b.label || 'sub-agent') : 'main', line: planLine(b),
    findings: arr(b.divergence).map(divergenceText),
  }))
  return { rows, unrecorded: all.length - rows.length }
}
