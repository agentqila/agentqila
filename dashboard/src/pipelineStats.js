/*
 * What a pipeline-graph box says about one stage over a window, and what its click-through panel repeats.
 *
 * The numbers are made on the server (trace.stage_summary); this file only words them, so a box and the panel that
 * opens from it read the same fields through the same function (boxStats). A stage "ran" when any step did not skip;
 * it "acted" when it applied, warned or blocked; errors are counted apart and never as acted.
 */
const n0 = (v) => (typeof v === 'number' && isFinite(v) ? v : 0)
const arr = (v) => (Array.isArray(v) ? v : [])
const ACTED = ['applied', 'warned', 'blocked']

/** Counts of a stage: the server's fields, or (an older server) derived from its per-action request counts. */
export function stageCounts(node) {
  const acts = (node && node.actions) || {}
  const skipped = n0(acts.skipped)
  const has = (k) => node && node[k] !== undefined && node[k] !== null
  const ran = has('ran') ? n0(node.ran) : Object.entries(acts).reduce((a, [k, v]) => a + (k === 'skipped' ? 0 : n0(v)), 0)
  const acted = has('acted') ? n0(node.acted) : ACTED.reduce((a, k) => a + n0(acts[k]), 0)
  const errors = has('errors') ? n0(node.errors) : n0(acts.error)
  let state = node && node.state
  if (!state) {
    if (ran === 0 && skipped > 0) state = node && node.group === 'compression' ? 'nothing_eligible' : 'off'
    else state = ran === 0 ? 'none' : 'ran'
  }
  return { ran, acted, errors, state }
}

/** The action whose colour a box wears: skipped when off, otherwise the commonest acted action, else passed. */
export function stageAction(node) {
  const { ran, acted, errors, state } = stageCounts(node)
  if (state === 'off' || state === 'nothing_eligible') return 'skipped'
  if (state === 'none') return 'none'
  const acts = (node && node.actions) || {}
  if (errors > 0 && errors >= acted && errors * 2 >= ran) return 'error'
  let best = null
  for (const a of ACTED) if (n0(acts[a]) > 0 && (best === null || n0(acts[a]) > n0(acts[best]))) best = a
  if (best) return best
  return acted > 0 ? 'applied' : 'passed'
}

const clip = (t, n) => (t.length > n ? t.slice(0, n - 1) + '…' : t)

/** Words for a box and its tooltip. `total` is the requests in the window. */
export function boxStats(node, total) {
  const { ran, acted, errors, state } = stageCounts(node)
  const N = n0(total)
  const reasons = (node && node.skip_reasons) || []
  const top = (node && node.top_decisions) || []
  const reason = reasons.length ? reasons[0].text : ''
  const enable = (node && node.enable) || ''
  let line1
  let line2
  if (state === 'off') {
    line1 = 'off'
    line2 = reason ? clip(reason, 20) : 'every step skipped'
  } else if (state === 'nothing_eligible') {
    line1 = 'ran, nothing eligible'
    line2 = 'acted 0'
  } else if (state === 'none') {
    line1 = 'no steps'
    line2 = ''
  } else {
    line1 = `ran ${ran} of ${N}`
    line2 = `acted ${acted}`
  }
  const tip = []
  if (state === 'off') {
    tip.push(`Off in this window: every step skipped${reason ? ` ("${reason}")` : ''}.`)
    if (enable) tip.push(`To turn it on: ${enable}.`)
  } else if (state === 'nothing_eligible') {
    tip.push('Ran, but nothing was eligible: every step skipped.')
    for (const r of reasons) tip.push(`  ${r.requests} × ${r.text}`)
  } else if (state === 'none') {
    tip.push('No steps recorded in this window.')
  } else {
    tip.push(`Ran in ${ran} of ${N} requests; acted (applied, warned or blocked) in ${acted}${errors ? `; errors in ${errors}` : ''}.`)
  }
  if (top.length && state !== 'nothing_eligible') {
    tip.push('Top decisions:')
    for (const d of top.slice(0, 3)) tip.push(`  ${d.requests} × ${d.action}: ${clip(d.text, 140)}`)
  }
  // What the stage would act on (trace.STAGE_NOTES), whatever its state: e.g. why the dictionary finds nothing.
  if (node && node.note) tip.push(node.note)
  return { ran, acted, errors, state, line1, line2, errText: errors ? `err ${errors}` : '', reason, enable, tip }
}

/** Glow follows the acted rate (acted of the requests it ran in); opacity follows how often it ran. */
export function boxLook(node, total) {
  const { ran, acted, state } = stageCounts(node)
  const N = n0(total)
  if (state === 'off' || state === 'nothing_eligible' || state === 'none') return { glow: 0, opacity: 0.6 }
  return { glow: ran ? Math.min(1, acted / ran) : 0, opacity: 0.65 + 0.35 * (N ? Math.min(1, ran / N) : 0) }
}

/** The click-through panel's model, read from the same summary the server makes for the graph node. */
export function panelModel(summary, windowRequests) {
  const s = summary || {}
  const total = windowRequests !== undefined ? windowRequests : s.window_requests
  const b = boxStats(s, total)
  const byAction = Object.entries(s.by_action || {}).map(([action, requests]) => ({ action, requests: n0(requests) }))
    .sort((x, y) => y.requests - x.requests)
  return { head: `${b.line1} · ${b.line2}${b.errors ? ` · ${b.errText}` : ''}`, box: b, byAction, decisions: (s.top_decisions || []).slice(0, 5) }
}

/* A sub-stage's state -> the action its box shows (trace.SUB_STATE_ACTION). */
const SUB_STATE_ACTION = { queued: 'applied', written: 'applied', skipped: 'skipped', error: 'error', passed: 'passed' }

/**
 * One request's steps with the sub-stages some rows carry in detail.stages (run / turn and tool calls in the
 * provider_policy and response_scan rows, the six recording stages in the one `recording` row) expanded into steps
 * of their own, so each still gets its box. The host rows stay as they are.
 */
export function expandSubStages(steps) {
  const out = []
  for (const s of Array.isArray(steps) ? steps : []) {
    out.push(s)
    const stages = s && s.detail && typeof s.detail === 'object' ? s.detail.stages : null
    if (!stages || typeof stages !== 'object') continue
    for (const [component, st] of Object.entries(stages)) {
      if (!st || typeof st !== 'object') continue
      out.push({
        component, action: SUB_STATE_ACTION[st.state] || 'passed',
        decision: st.note ? `${st.state}: ${st.note}` : String(st.state || ''),
        tokens_before: 0, tokens_after: 0, duration_ms: 0, detail: { count: st.count, state: st.state }, sub: true,
      })
    }
  }
  return out
}

/** Top-decision rows as bars: width is relative to the largest count; the text splits into a title and a details line
 *  at the first ': ' (the server's wording is unchanged and never dropped). */
export function decisionBars(decisions) {
  const rows = arr(decisions).map((d) => ({ n: n0(d && d.requests), action: (d && d.action) || '', text: String((d && d.text) || '') }))
  const max = Math.max(1, ...rows.map((r) => r.n))
  return rows.map((r) => {
    const i = r.text.indexOf(': ')
    const title = i > 0 ? r.text.slice(0, i) : r.text
    const sub = i > 0 ? r.text.slice(i + 2) : ''
    return { requests: r.n, action: r.action, title, sub, pct: Math.round((r.n / max) * 1000) / 10, text: r.text }
  })
}

/** The 'By action' rows as shares of their total, for a stacked bar. */
export function actionShares(byAction) {
  const rows = arr(byAction).map((r) => ({ action: r.action, requests: n0(r.requests) })).filter((r) => r.requests > 0)
  const total = rows.reduce((a, r) => a + r.requests, 0)
  return rows.map((r) => ({ ...r, pct: total ? Math.round((r.requests / total) * 1000) / 10 : 0 }))
}
