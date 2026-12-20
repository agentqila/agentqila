/*
 * TraceFlowGraph: the AgentQila pipeline drawn as a left-to-right flow graph.
 *
 * Self-contained: give it graph nodes (window mode) or one request's steps
 * (request mode) and it draws the fixed layout below. Nothing is fetched here.
 *
 *   Claude Code → provider_policy → run_tracker → tool_filter → budget → tool_decisions → responses_store → ask_first → prompt_scoring
 *     → secret_guard
 *     → content_moderation → pii_vault
 *     → [compression: json_toon | html_extract | log_collapse | bm25_select | dictionary | dedup | compiler]
 *     → cache_check → runaway_guard → rule_actions → cache_guard → auto_cache → debug_hold → forward → Anthropic
 *   Anthropic → tool_withhold → response_scan → tool_calls → reply_moderation → vault_restore → usage_record
 *     → back to Claude Code
 *     (drawn beneath)
 *   usage_record ⇢ [recording: cbe_eval | content_store | debug_log | runs_db | otel_export | live_feed |
 *     decision_summary]
 *     (where the request's data is written; drawn beneath the response lane)
 *
 * Props
 *   nodes     graph nodes from /api/trace/graph, or components from /api/trace/request
 *             (optional: falls back to FLOW_COMPONENTS, which mirrors trace.py COMPONENTS)
 *   steps     one request's steps (request mode)
 *   usage     optional usage row of that request (sizes the token flow)
 *   timing    optional timing block of that request (the forward node shows time to first byte)
 *   mode      'window' | 'request'
 *   total     requests in the window (window mode; "ran N of M")
 *   selected  selected component id
 *   onSelect  (componentId) => void
 */
import { fmtMoney } from '../ds/format'
import { autoZoom, clampZoom, isDrag, loadZoom, saveZoom, scrollAfterZoom, stepZoom, wheelZoom, zoomKey, ZOOM_MAX, ZOOM_MIN } from '../ds/graphZoom'
import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ACTION_COLOR } from './traceShared'
import { fmtMsFine } from '../traceTiming'
import { totalInput, LEGACY_STEP_USD_NOTE } from '../tokenKinds'
import { boxStats, boxLook, stageAction, stageCounts, expandSubStages } from '../pipelineStats'

const stageCountsRan = (c) => stageCounts(c).ran

/* Mirrors context_compiler/trace.py COMPONENTS: (id, label, group, phase). */
export const FLOW_COMPONENTS = [
  ['attribution', 'Attribution', 'policy', 1],
  ['provider_policy', 'Provider policy', 'policy', 1],
  ['run_tracker', 'Run / turn', 'observe', 1],
  ['prompt', 'Registry prompt', 'policy', 1],
  ['tool_filter', 'Tool filter', 'policy', 1],
  ['budget', 'Budget', 'policy', 1],
  ['tool_decisions', 'Tool decisions', 'observe', 1],
  ['app', 'App step', 'observe', 1],
  ['llm_ext', 'External LLM call', 'observe', 1],
  ['responses_store', 'Responses storage', 'policy', 1],
  ['ask_first', 'Ask first', 'guard', 1],
  ['prompt_scoring', 'Prompt scoring', 'guard', 1],
  ['secret_guard', 'Secret guard', 'safety', 1],
  ['content_moderation', 'Content moderation', 'safety', 1],
  ['pii_vault', 'PII / vault', 'safety', 1],
  ['json_toon', 'JSON → TOON', 'compression', 1],
  ['html_extract', 'HTML extract', 'compression', 1],
  ['log_collapse', 'Log collapse', 'compression', 1],
  ['bm25_select', 'BM25 select', 'compression', 1],
  ['dictionary', 'Dictionary', 'compression', 1],
  ['dedup', 'Dedup', 'compression', 1],
  ['compiler', 'Compiler', 'compression', 1],
  ['stale_truncate', 'Stale truncate', 'cache', 1],
  ['checkpoint', 'Checkpoint', 'cache', 1],
  ['cache_check', 'Cache check', 'cache', 1],
  ['runaway_guard', 'Runaway guard', 'guard', 1],
  ['rule_actions', 'Rule actions', 'guard', 1],
  ['cache_guard', 'Cache guard', 'cache', 1],
  ['auto_cache', 'Auto cache', 'cache', 1],
  ['debug_hold', 'Debug hold', 'guard', 1],
  ['forward', 'Forward', 'io', 1],
  ['tool_withhold', 'Tool withhold', 'safety', 1],
  ['response_scan', 'Response scan', 'safety', 1],
  ['tool_calls', 'Tool calls', 'observe', 1],
  ['reply_moderation', 'Reply moderation', 'safety', 1],
  ['vault_restore', 'Vault restore', 'safety', 1],
  ['usage_record', 'Usage record', 'io', 1],
  ['cbe_eval', 'CBE eval', 'recording', 1],
  ['content_store', 'Content store', 'recording', 1],
  ['debug_log', 'Debug log', 'recording', 1],
  ['runs_db', 'Runs DB', 'recording', 1],
  ['otel_export', 'OTel export', 'recording', 1],
  ['live_feed', 'Live feed', 'recording', 1],
  ['decision_summary', 'Decision record', 'recording', 1],
].map(([id, label, group, phase]) => ({ id, label, group, phase }))
export const ACTIVE_PHASE = 1

/* One palette for the whole dashboard: action colours come from traceShared. */
const UNTOUCHED = '#374151'
const colorOf = (action) => ACTION_COLOR[action] || UNTOUCHED
const SELECT_COLOR = '#f3f4f6'
const RANK = ['blocked', 'error', 'applied', 'warned', 'passed', 'skipped']
const FIRED = ['applied', 'warned', 'blocked', 'error']

const PRE = ['attribution', 'provider_policy', 'run_tracker', 'prompt', 'tool_filter', 'budget', 'tool_decisions', 'responses_store', 'ask_first', 'prompt_scoring', 'secret_guard', 'content_moderation', 'pii_vault']
const BRANCHES = ['json_toon', 'html_extract', 'log_collapse', 'bm25_select', 'dictionary', 'dedup', 'compiler']
const POST = ['stale_truncate', 'checkpoint', 'cache_check', 'runaway_guard', 'rule_actions', 'cache_guard', 'auto_cache', 'debug_hold', 'forward']
// Drawn right to left beneath the request row: the reply flows back from the sink to the source. The tool gate sees
// the reply first (slice 2 spec 6.1: a withheld call never reaches the scans, moderation or restore).
const RESPONSE = ['tool_withhold', 'response_scan', 'tool_calls', 'reply_moderation', 'vault_restore', 'usage_record']
export const RECORDING = ['cbe_eval', 'content_store', 'debug_log', 'runs_db', 'otel_export', 'live_feed', 'decision_summary']

const n0 = (v) => (typeof v === 'number' && isFinite(v) ? v : 0)
const arr = (v) => (Array.isArray(v) ? v : [])

export function fmtTok(v) {
  const n = n0(v)
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M'
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k'
  return String(Math.round(n))
}

function fmtUsd(v) {
  return fmtMoney(n0(v))
}

/* ── fixed layout ─────────────────────────────────────────────── */
const PAD = 16
const GAP = 34
const NW = 86          // chain node width
const NH = 54          // chain node height
const END_W = 78       // source / sink width
const BOX_W = 178      // compression box width
const BW = 116          // branch node width
const BH = 48          // branch node height (label + two stat lines)
const BGAP = 8
const BOX_TITLE = 22

export function buildLayout() {
  const pos = {}
  const boxH = BOX_TITLE + BRANCHES.length * (BH + BGAP) - BGAP + 10
  const box = { x: 0, y: PAD, w: BOX_W, h: boxH }
  const mainY = box.y + boxH / 2
  let x = PAD
  pos.source = { x, y: mainY - NH / 2, w: END_W, h: NH }
  x += END_W + GAP
  for (const id of PRE) { pos[id] = { x, y: mainY - NH / 2, w: NW, h: NH }; x += NW + GAP }
  box.x = x
  BRANCHES.forEach((id, i) => {
    pos[id] = { x: x + 8, y: box.y + BOX_TITLE + i * (BH + BGAP), w: BW, h: BH, branch: true }
  })
  x += BOX_W + GAP
  for (const id of POST) { pos[id] = { x, y: mainY - NH / 2, w: NW, h: NH }; x += NW + GAP }
  pos.sink = { x, y: mainY - NH / 2, w: END_W, h: NH }
  const width = x + END_W + PAD
  const respY = box.y + boxH + 48
  // the response lane runs right to left, one column each under forward, auto cache, rule actions, runaway guard,
  // cache check and the middle of the compression box
  const RESP_X = [pos.forward.x, pos.auto_cache.x, pos.rule_actions.x, pos.runaway_guard.x, pos.cache_check.x,
    box.x + (BOX_W - NW) / 2]
  RESPONSE.forEach((id, i) => { pos[id] = { x: RESP_X[i], y: respY - NH / 2, w: NW, h: NH } })
  // recording group: where this request's data is written, beneath the response lane
  // right-aligned under usage_record, so the one edge into it drops straight down
  const recW = RECORDING.length * (BW + BGAP) + 8
  const recBox = { x: pos.usage_record.x + NW - recW, y: respY + NH / 2 + 26, w: recW, h: BOX_TITLE + BH + 10 }
  RECORDING.forEach((id, i) => {
    pos[id] = { x: recBox.x + 8 + i * (BW + BGAP), y: recBox.y + BOX_TITLE, w: BW, h: BH, branch: true }
  })
  pos.recording = { x: recBox.x, y: recBox.y, w: recBox.w, h: recBox.h }
  const height = recBox.y + recBox.h + PAD

  const R = (id) => [pos[id].x + pos[id].w, pos[id].y + pos[id].h / 2]
  const L = (id) => [pos[id].x, pos[id].y + pos[id].h / 2]
  const line = (a, b) => `M${a[0]},${a[1]} L${b[0]},${b[1]}`
  const curve = (a, b) => {
    const dx = Math.max(16, (b[0] - a[0]) / 2)
    return `M${a[0]},${a[1]} C${a[0] + dx},${a[1]} ${b[0] - dx},${b[1]} ${b[0]},${b[1]}`
  }

  // order = position along the request's path; edges leaving a blocking node or later are dimmed
  const order = { source: 0 }
  // derived from the chain lengths, so a new PRE / POST node never shares a position with its neighbour
  PRE.forEach((id, i) => { order[id] = 1 + i })
  const branchAt = 1 + PRE.length
  BRANCHES.forEach((id) => { order[id] = branchAt })
  POST.forEach((id, i) => { order[id] = branchAt + 1 + i })
  order.sink = branchAt + 1 + POST.length
  RESPONSE.forEach((id, i) => { order[id] = order.sink + 1 + i })
  const recAt = order.sink + 1 + RESPONSE.length
  RECORDING.forEach((id) => { order[id] = recAt })
  order.recording = recAt

  const edges = []
  const chain = ['source', ...PRE]
  for (let i = 0; i < chain.length - 1; i++) {
    edges.push({ id: `${chain[i]}>${chain[i + 1]}`, from: chain[i], to: chain[i + 1], d: line(R(chain[i]), L(chain[i + 1])) })
  }
  for (const b of BRANCHES) {
    edges.push({ id: `pii_vault>${b}`, from: 'pii_vault', to: b, branch: b, d: curve(R('pii_vault'), L(b)) })
    edges.push({ id: `${b}>cache_check`, from: b, to: 'cache_check', branch: b, d: curve(R(b), L('cache_check')) })
  }
  const post = [...POST, 'sink']
  for (let i = 0; i < post.length - 1; i++) {
    edges.push({ id: `${post[i]}>${post[i + 1]}`, from: post[i], to: post[i + 1], d: line(R(post[i]), L(post[i + 1])) })
  }
  const sinkCx = pos.sink.x + pos.sink.w / 2
  const srcCx = pos.source.x + pos.source.w / 2
  const first = RESPONSE[0]
  edges.push({ id: `sink>${first}`, from: 'sink', to: first, response: true,
    d: `M${sinkCx},${pos.sink.y + NH} L${sinkCx},${respY} L${pos[first].x + NW},${respY}` })
  for (let i = 0; i < RESPONSE.length - 1; i++) {
    const a = RESPONSE[i], b = RESPONSE[i + 1]
    edges.push({ id: `${a}>${b}`, from: a, to: b, response: true, d: line(L(a), R(b)) })
  }
  edges.push({ id: 'usage_record>source', from: 'usage_record', to: 'source', response: true,
    d: `M${pos.usage_record.x},${respY} L${srcCx},${respY} L${srcCx},${pos.source.y + NH}` })
  // one edge into the recording group (the writes happen off the request path)
  const urCx = pos.usage_record.x + NW / 2
  edges.push({ id: 'usage_record>recording', from: 'usage_record', to: 'recording', response: true, record: true,
    d: `M${urCx},${respY + NH / 2} L${urCx},${recBox.y}` })
  for (const e of edges) e.order = order[e.from]

  return { pos, box, recBox, edges, width, height, mainY, respY, order }
}

const LAYOUT = buildLayout()

/* ── data derivation ──────────────────────────────────────────── */
function strongest(actions) {
  let best = null
  for (const a of actions) if (best === null || RANK.indexOf(a) < RANK.indexOf(best)) best = a
  return best
}

/** One summary per component from a request's steps. */
export function summarizeSteps(steps) {
  const by = {}
  for (const s of expandSubStages(arr(steps))) {
    if (!s || !s.component) continue
    const c = (by[s.component] = by[s.component] || { steps: [], before: 0, after: 0, ms: 0 })
    c.steps.push(s)
    c.before += n0(s.tokens_before)
    c.after += n0(s.tokens_after)
    c.ms += n0(s.duration_ms)
  }
  for (const c of Object.values(by)) {
    c.action = strongest(c.steps.map((s) => s.action))
    c.reduced = c.before > 0 && c.after < c.before && c.action !== 'blocked' && c.action !== 'error'
    c.saved = c.reduced ? c.before - c.after : 0
  }
  return by
}

const CHAR_W = 0.6 // monospace glyph width / font size

/** Lines and font size so a label fits inside a node `width` px wide (at most `maxLines` lines). */
export function fitLabel(label, width, maxLines = 2, size = 11.5) {
  const room = width - 10
  const fits = (t, fs) => t.length * fs * CHAR_W <= room
  let lines = [label]
  if (!fits(label, size) && maxLines > 1 && label.includes(' ')) {
    const words = label.split(' ')
    let bestDiff = Infinity
    for (let i = 1; i < words.length; i++) {
      const a = words.slice(0, i).join(' ')
      const b = words.slice(i).join(' ')
      const diff = Math.max(a.length, b.length)
      if (diff < bestDiff) { bestDiff = diff; lines = [a, b] }
    }
  }
  const longest = Math.max(...lines.map((l) => l.length))
  const fs = Math.max(8, Math.min(size, room / (longest * CHAR_W)))
  return { lines, size: Math.round(fs * 10) / 10 }
}

/* Everything the SVG needs, computed once per input change. */
export function computeFlow({ nodes, steps, usage, mode, total, timing }) {
  const given = {}
  for (const n of arr(nodes)) if (n && n.id) given[n.id] = n
  const comps = FLOW_COMPONENTS.map((c) => {
    const g = given[c.id] || {}
    const phase = g.phase != null ? n0(g.phase) : c.phase
    const human = g.label && g.label !== g.id && !/^[a-z0-9]+(_[a-z0-9]+)+$/.test(g.label) ? g.label : c.label
    return { ...c, ...g, label: human, phase, active: g.active != null ? !!g.active : phase <= ACTIVE_PHASE }
  })
  const isReq = mode === 'request'
  const by = isReq ? summarizeSteps(steps) : {}
  const totalReq = n0(total)

  const info = {}
  for (const c of comps) {
    const s = by[c.id]
    let action
    let stat
    let stat2 = ''
    let errText = ''
    let opacity = 1
    let glow = 0
    const tip = [c.label]
    if (isReq) {
      action = s ? s.action : 'none'
      const ttfb = c.id === 'forward' && timing && Number.isFinite(Number(timing.upstream_ttfb_ms)) && timing.upstream_ttfb_ms !== null
        ? Number(timing.upstream_ttfb_ms) : null
      stat = s ? `${s.action} · ${ttfb !== null ? 'ttfb ' + fmtMsFine(ttfb) : fmtMsFine(s.ms)}` : 'not touched'
      if (!s) opacity = 0.45
      if (s) {
        tip[0] += ` — ${s.action}`
        for (const st of s.steps) if (st.decision) tip.push(st.decision)
        if (s.reduced) tip.push(`${fmtTok(s.before)} → ${fmtTok(s.after)} tokens`)
        tip.push(`${fmtMsFine(s.ms)}${ttfb !== null ? ` · time to first byte ${fmtMsFine(ttfb)}` : ''}`)
      } else tip.push('not touched by this request')
    } else {
      action = stageAction(c)
      const b = boxStats(c, totalReq)
      const look = boxLook(c, totalReq)
      stat = b.line1
      stat2 = b.line2
      errText = b.errText
      opacity = look.opacity
      glow = look.glow
      tip.push(...b.tip)
      const acts = Object.entries(c.actions || {}).map(([a, k]) => `${a} ${k}`).join(', ')
      if (acts) tip.push(`By action (requests): ${acts}`)
      if (n0(c.tokens_saved) > 0) tip.push(`${fmtTok(c.tokens_saved)} tokens saved · ≈${fmtUsd(c.usd_saved)} est. at the blended input price (${LEGACY_STEP_USD_NOTE})`)
    }
    if (!c.active) {
      opacity = 0.35
      glow = 0
      stat = 'not active yet'
      stat2 = ''
      errText = ''
      tip.splice(1, tip.length - 1, 'not active yet', c.note || 'Not wired in the proxy yet.')
    }
    info[c.id] = { comp: c, sum: s, action, stat, stat2, errText, opacity, glow, title: tip.join('\n'), fit: fitLabel(c.label, (LAYOUT.pos[c.id] || {}).branch ? BW : NW, (LAYOUT.pos[c.id] || {}).branch ? 1 : 2) }
  }

  // blocking node (request mode): first blocked node along the path
  let blockOrder = null
  let blockedId = null
  if (isReq) {
    for (const c of comps) {
      const o = LAYOUT.order[c.id]
      if (by[c.id] && by[c.id].action === 'blocked' && (blockOrder === null || o < blockOrder)) {
        blockOrder = o
        blockedId = c.id
      }
    }
  }

  // tokens flowing along each edge
  const flow = {}
  const label = {}
  if (isReq) {
    const allSaved = Object.values(by).reduce((a, s) => a + s.saved, 0)
    const maxBefore = Object.values(by).reduce((a, s) => Math.max(a, s.before), 0)
    const u = usage || {}
    // Total input sent: uncached + cache read + cache write (which already includes its 1h part).
    const sent = totalInput(usage)
    let t = Math.max(sent > 0 ? sent + allSaved : 0, maxBefore)
    const cut = (id) => (by[id] ? by[id].saved : 0)
    flow['source>provider_policy'] = t
    for (let i = 0; i < PRE.length; i++) {
      t -= cut(PRE[i])
      if (i < PRE.length - 1) flow[`${PRE[i]}>${PRE[i + 1]}`] = t
    }
    let boxSaved = 0
    for (const b of BRANCHES) {
      const s = by[b]
      flow[`pii_vault>${b}`] = s ? s.before : 0
      flow[`${b}>cache_check`] = s ? (s.reduced ? s.after : s.before) : 0
      boxSaved += cut(b)
    }
    t -= boxSaved
    const post = [...POST, 'sink']
    for (let i = 0; i < post.length - 1; i++) {
      t -= cut(post[i])
      flow[`${post[i]}>${post[i + 1]}`] = t
    }
    const out = n0(u.output_tokens)
    for (const id of [`sink>${RESPONSE[0]}`, ...RESPONSE.slice(1).map((b, i) => `${RESPONSE[i]}>${b}`), 'usage_record>source']) flow[id] = out
    flow['usage_record>recording'] = RECORDING.filter((id) => by[id] && FIRED.includes(by[id].action)).length
    for (const e of LAYOUT.edges) {
      const s = by[e.from]
      if (s && s.reduced && !e.response && (!e.branch || e.from === e.branch)) label[e.id] = `${fmtTok(s.before)} → ${fmtTok(s.after)}`
    }
  } else {
    const ran = (id) => (info[id] ? stageCountsRan(info[id].comp) : 0)
    for (const e of LAYOUT.edges) {
      const id = e.branch || (info[e.to] ? e.to : e.from)
      flow[e.id] = ran(id)
      const src = info[e.from]
      if (src && src.comp.active && !e.response && n0(src.comp.tokens_saved) > 0 && (!e.branch || e.from === e.branch)) {
        label[e.id] = `−${fmtTok(src.comp.tokens_saved)} tok`
      }
    }
  }
  const maxFlow = Math.max(1, ...Object.values(flow).map(n0))
  // a request always passes through the compression box; if no branch touched it, draw them all as pass-through
  const anyBranch = isReq && BRANCHES.some((b) => by[b])

  const edges = LAYOUT.edges.map((e) => {
    const f = n0(flow[e.id])
    let state = 'on'
    if (blockOrder !== null && e.order >= blockOrder) state = 'dim'
    else if (e.branch && isReq) {
      const s = by[e.branch]
      state = s && FIRED.includes(s.action) ? 'on' : s || !anyBranch ? 'idle' : 'off'
    } else if (e.branch && f === 0) state = 'off'
    else if (!isReq && f === 0) state = 'idle'
    let width = 1.5 + 4 * (f / maxFlow)
    if (state === 'off' || state === 'dim') width = 1.25
    if (isReq && maxFlow <= 1 && state === 'on') width = 2
    return { ...e, state, width, label: state === 'dim' ? null : label[e.id] || null, flow: f }
  })

  return { info, edges, blockedId, blockOrder }
}

/* ── rendering ────────────────────────────────────────────────── */
const EDGE_STROKE = { on: '#22d3ee', idle: '#475569', off: '#1f2937', dim: '#1f2937' }
const MARKER = { on: 'tfg-arrow-on', idle: 'tfg-arrow-idle', off: 'tfg-arrow-off', dim: 'tfg-arrow-off' }

function midpoint(e) {
  const p = LAYOUT.pos
  const a = p[e.from]
  const b = p[e.to]
  if (e.branch) {
    // label sits just above the branch's outgoing edge, inside the box
    return { x: a.x + a.w + 4, y: a.y + a.h / 2 - 4, anchor: 'start' }
  }
  return { x: (a.x + a.w + b.x) / 2, y: LAYOUT.mainY - NH / 2 - 7, anchor: 'middle' }
}

function EndNode({ id, label, sub }) {
  const p = LAYOUT.pos[id]
  return (
    <g>
      <rect className="tfg-end" x={p.x} y={p.y} width={p.w} height={p.h} rx={p.h / 2}
        fill="rgba(34,211,238,0.06)" stroke="rgba(34,211,238,0.45)" strokeWidth={1.25} />
      <text x={p.x + p.w / 2} y={p.y + p.h / 2 - 2} textAnchor="middle" className="tfg-lbl tfg-endt" fontSize={12} fill="#e5e7eb" fontWeight={600}>{label}</text>
      <text x={p.x + p.w / 2} y={p.y + p.h / 2 + 13} textAnchor="middle" className="tfg-stat tfg-endt" fontSize={10} fill="#6b7280">{sub}</text>
    </g>
  )
}

/* Second stat line: "acted N", with the error count in the error colour when there is one. */
function StatLine({ x, y, size, text, err, fill }) {
  return (
    <text className="tfg-stat" x={x} y={y} textAnchor="middle" fontSize={size} fill={fill}>
      {text}
      {err ? <tspan fill={colorOf('error')}>{' · ' + err}</tspan> : null}
    </text>
  )
}

function FlowNode({ id, data, selected, blocked, onSelect }) {
  const p = LAYOUT.pos[id]
  const { comp, action, stat, stat2, errText, opacity, glow, title, fit } = data
  const lines = fit.lines
  const statSize = fitLabel(stat, p.w, 1, p.branch ? 9 : 9.5).size
  const stat2Size = fitLabel(stat2 + (errText ? ' · ' + errText : ''), p.w, 1, p.branch ? 9 : 9.5).size
  const color = colorOf(action)
  const inactive = !comp.active
  const statFill = inactive ? '#6b7280' : '#9ca3af'
  const cx = p.x + p.w / 2
  const fill = inactive ? 'rgba(255,255,255,0.015)' : color + (action === 'none' ? '33' : '22')
  const stroke = inactive ? '#4b5563' : color
  const filter = glow > 0.02 && action !== 'none' ? `drop-shadow(0 0 ${(2 + 9 * glow).toFixed(1)}px ${color}${glow > 0.5 ? 'cc' : '88'})` : undefined
  const select = () => onSelect && onSelect(id)
  const labelY = p.branch ? p.y + 12 : p.y + (lines.length > 1 ? 14 : 20)
  return (
    <g className="tfg-node" tabIndex={0} role="button" aria-pressed={selected}
      aria-label={title.replace(/\.?\n/g, '. ')}
      onClick={select}
      onKeyDown={(ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); select() } }}
      style={{ cursor: 'pointer', outline: 'none' }}>
      <title>{title}</title>
      {selected && (
        <rect x={p.x - 4} y={p.y - 4} width={p.w + 8} height={p.h + 8} rx={10}
          fill="none" stroke={SELECT_COLOR} strokeWidth={2} />
      )}
      <rect className="tfg-ring" x={p.x - 4} y={p.y - 4} width={p.w + 8} height={p.h + 8} rx={10}
        fill="none" stroke="transparent" strokeWidth={2} strokeDasharray="3 3" />
      <g opacity={opacity}>
        <rect className={`tfg-nb tfg-c-${comp.group}${inactive ? ' idle' : ''}${blocked ? ' blk' : ''}`} x={p.x} y={p.y} width={p.w} height={p.h} rx={7} fill={fill} stroke={stroke}
          strokeWidth={blocked ? 2.25 : 1.25} strokeDasharray={inactive ? '4 3' : undefined}
          style={filter ? { filter } : undefined} />
        {/* the status (applied / passed / warned / blocked / error / skipped) rides on top of the category colour as a dot */}
        {!inactive && <circle className="tfg-sd" cx={p.x + p.w - 6} cy={p.y + 6} r={3.5} fill={color} />}
        {p.branch ? (
          <>
            <text x={cx} y={labelY} className="tfg-lbl" textAnchor="middle" fontSize={fit.size} fontWeight={600} fill="#e5e7eb">{lines[0]}</text>
            <text x={cx} y={stat2 ? p.y + 27 : p.y + 33} className="tfg-stat" textAnchor="middle" fontSize={statSize} fill={statFill}>{stat}</text>
            {stat2 ? <StatLine x={cx} y={p.y + 41} size={stat2Size} text={stat2} err={errText} fill={statFill} /> : null}
          </>
        ) : (
          <>
            {lines.map((l, i) => (
              <text key={i} x={cx} y={labelY + i * 12} className="tfg-lbl" textAnchor="middle" fontSize={fit.size} fontWeight={600} fill="#e5e7eb">{l}</text>
            ))}
            <text x={cx} y={stat2 ? p.y + p.h - 15 : p.y + p.h - 8} className="tfg-stat" textAnchor="middle" fontSize={statSize} fill={statFill}>{stat}</text>
            {stat2 ? <StatLine x={cx} y={p.y + p.h - 4} size={stat2Size} text={stat2} err={errText} fill={statFill} /> : null}
          </>
        )}
      </g>
    </g>
  )
}

export default function TraceFlowGraph({ nodes, steps, usage, timing = null, mode = 'window', total, selected, onSelect, className = '', toolbar = true, defaultZoom = null }) {
  const wrap = useRef(null)
  const pending = useRef(null)
  const press = useRef(null)
  const [zoomSet, setZoomSet] = useState(() => { const saved = loadZoom(); return saved != null ? saved : (defaultZoom != null ? clampZoom(defaultZoom) : null) })   // a saved zoom wins; else defaultZoom (the pipeline: 40%); null = fit to the card (never below 100%)
  const [viewW, setViewW] = useState(0)
  const [grab, setGrab] = useState(false)
  const [canPan, setCanPan] = useState(false)
  const [hinted, setHinted] = useState(true)
  const flow = useMemo(() => computeFlow({ nodes, steps, usage, mode, total, timing }), [nodes, steps, usage, mode, total, timing])
  const { pos, box, recBox, width, height, respY } = LAYOUT
  const isReq = mode === 'request'
  const base = Math.round(width * 1.25)   // the 100% size: the drawing at 1.25x its units
  const auto = autoZoom(viewW, base)
  const z = zoomSet == null ? auto : zoomSet
  const zRef = useRef(z)
  zRef.current = z
  const setZoom = (nz, pointer) => {
    const el = wrap.current
    const next = clampZoom(nz)
    if (el) pending.current = scrollAfterZoom(el.scrollLeft, pointer == null ? el.clientWidth / 2 : pointer, zRef.current, next)
    setZoomSet(next); saveZoom(next)
  }
  const fit = () => { pending.current = 0; setZoomSet(null); saveZoom(null) }
  useLayoutEffect(() => {
    const el = wrap.current
    if (el && pending.current != null) { el.scrollLeft = pending.current; pending.current = null }
    if (el) { const cp = el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1; setCanPan((c) => (c === cp ? c : cp)) }
  })
  useEffect(() => {
    const el = wrap.current
    if (!el) return undefined
    const measure = () => setViewW(el.clientWidth)
    measure()
    let ro = null
    if (typeof ResizeObserver !== 'undefined') { ro = new ResizeObserver(measure); ro.observe(el) }
    // Ctrl/Cmd + wheel (and a trackpad pinch, which arrives as ctrl + wheel) zooms around the pointer; a plain wheel scrolls the page
    const onWheel = (e) => {
      if (e.shiftKey && !(e.ctrlKey || e.metaKey)) { if (el.scrollWidth > el.clientWidth) { e.preventDefault(); el.scrollLeft += e.deltaY || e.deltaX; setHinted(false) } return }
      if (!(e.ctrlKey || e.metaKey)) return
      e.preventDefault()
      setHinted(false)
      setZoom(wheelZoom(zRef.current, e.deltaY), e.clientX - el.getBoundingClientRect().left)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => { if (ro) ro.disconnect(); el.removeEventListener('wheel', onWheel) }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps
  const onKeyDown = (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return
    const k = zoomKey(e.key)
    if (!k) return
    e.preventDefault()
    setHinted(false)
    if (k === 'in') setZoom(stepZoom(z, 1)); else if (k === 'out') setZoom(stepZoom(z, -1)); else setZoom(1)
  }
  // drag to pan with the mouse; a press that moved more than 4px is not a click on a node
  const onPointerDown = (e) => {
    if (e.pointerType !== 'mouse' || e.button !== 0 || !wrap.current) return
    press.current = { x: e.clientX, y: e.clientY, left: wrap.current.scrollLeft, top: wrap.current.scrollTop, moved: false }
  }
  const onPointerMove = (e) => {
    const p = press.current
    if (!p || !wrap.current) return
    const dx = e.clientX - p.x
    const dy = e.clientY - p.y
    if (!p.moved && isDrag(dx, dy)) {
      p.moved = true; setGrab(true); setHinted(false)
      try { wrap.current.setPointerCapture(e.pointerId) } catch { /* not supported */ }
    }
    if (p.moved) { wrap.current.scrollLeft = p.left - dx; wrap.current.scrollTop = p.top - dy }
  }
  const onDoubleClick = (e) => {
    if (e.target.closest && e.target.closest('.tfg-node')) return   // a double click on a node is not a zoom
    if (zoomSet == null) setZoom(1); else fit()
    setHinted(false)
  }
  const onPointerUp = () => { if (press.current && press.current.moved) setTimeout(() => { press.current = null }, 0); else press.current = null; setGrab(false) }
  const onClickCapture = (e) => { if (press.current && press.current.moved) { e.stopPropagation(); e.preventDefault() } }
  const legend = [['applied', 'applied'], ['passed', 'passed'], ['warned', 'warned'], ['blocked', 'blocked'], ['error', 'error'], ['skipped', 'skipped']]

  return (
    <div className={className}>
      {toolbar && (
        <div className="tfg-zoombar" role="toolbar" aria-label="Zoom the pipeline graph" data-testid="tfg-zoombar">
          <button type="button" aria-label="Zoom out" title="Zoom out (-)" onClick={() => setZoom(stepZoom(z, -1))} disabled={z <= ZOOM_MIN}>&minus;</button>
          <button type="button" aria-label="Reset zoom" title="Reset to 100% (0)" className="tfg-zpct" onClick={() => setZoom(1)} data-testid="tfg-zoom-pct">{Math.round(z * 100)}%</button>
          <button type="button" aria-label="Zoom in" title="Zoom in (+)" onClick={() => setZoom(stepZoom(z, 1))} disabled={z >= ZOOM_MAX}>+</button>
          <button type="button" aria-label="Fit to width" title="Fit to the card width" onClick={fit}>Fit</button>
        </div>
      )}
      {toolbar && <p className={`tfg-hint${hinted ? '' : ' gone'}`} data-testid="tfg-hint" aria-hidden="true">Drag to move &middot; Ctrl+scroll to zoom</p>}
      <div ref={wrap} className={`tfg-scroll${canPan ? ' can-pan' : ''}${grab ? ' grabbing' : ''}`} style={{ overflow: 'auto' }} tabIndex={0} role="group"
        aria-label="Pipeline graph. Plus and minus zoom, 0 resets, Ctrl and the mouse wheel zoom, drag to pan."
        onKeyDown={onKeyDown} onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp} onPointerLeave={onPointerUp} onClickCapture={onClickCapture} onDoubleClick={onDoubleClick}>
      <svg viewBox={`0 0 ${width} ${height}`} width={Math.round(base * z)} role="group"
        aria-label={isReq ? 'Pipeline flow for one request' : 'Pipeline flow for the selected window'}
        style={{ display: 'block', maxWidth: 'none', fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace' }}>
        <style>{`
          .tfg-node:focus-visible .tfg-ring { stroke: ${SELECT_COLOR}; }
          .tfg-node:hover .tfg-ring { stroke: rgba(34,211,238,0.35); }
        `}</style>
        <defs>
          {Object.entries({ 'tfg-arrow-on': EDGE_STROKE.on, 'tfg-arrow-idle': EDGE_STROKE.idle, 'tfg-arrow-off': '#374151' }).map(([mid, c]) => (
            <marker key={mid} id={mid} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7"
              markerUnits="userSpaceOnUse" orient="auto-start-reverse">
              <path className={`tfg-m-${mid}`} d="M0,0 L10,5 L0,10 z" fill={c} />
            </marker>
          ))}
        </defs>

        {/* compression group */}
        <rect className="tfg-grp tfg-c-compression" x={box.x} y={box.y} width={box.w} height={box.h} rx={10}
          fill="rgba(255,255,255,0.02)" stroke="rgba(255,255,255,0.12)" strokeDasharray="2 3" />
        <text className="tfg-cap tfg-c-compression" x={box.x + 10} y={box.y + 15} fontSize={10.5} fill="#9ca3af" letterSpacing="0.08em">COMPRESSION</text>

        {/* recording group */}
      <rect className="tfg-grp tfg-c-recording" x={recBox.x} y={recBox.y} width={recBox.w} height={recBox.h} rx={10}
        fill="rgba(255,255,255,0.02)" stroke="rgba(255,255,255,0.12)" strokeDasharray="2 3" />
      <text className="tfg-cap tfg-c-recording" x={recBox.x + 10} y={recBox.y + 15} fontSize={10.5} fill="#9ca3af" letterSpacing="0.08em">RECORDING · where this request's data is written</text>

      {/* response lane caption */}
        <text x={pos.source.x + pos.source.w / 2 + 8} y={respY - 6} fontSize={10.5} fill="#6b7280" className="tfg-cap">response</text>

        {/* edges */}
        {flow.edges.map((e) => (
          <path key={e.id} className={`tfg-e-${e.state}`} d={e.d} fill="none" stroke={EDGE_STROKE[e.state]} strokeWidth={e.width}
            strokeOpacity={e.state === 'on' ? 0.75 : 1} strokeLinecap="round"
            strokeDasharray={e.state === 'dim' ? '4 4' : undefined}
            markerEnd={`url(#${MARKER[e.state]})`}>
            <title>{`${e.from} → ${e.to}${e.flow ? (isReq ? ` · ${fmtTok(e.flow)} tokens` : ` · ran ${e.flow}`) : ''}`}</title>
          </path>
        ))}
        {flow.edges.filter((e) => e.label).map((e) => {
          const m = midpoint(e)
          const w = e.label.length * 6.2 + 8
          const x0 = m.anchor === 'start' ? m.x - 2 : m.x - w / 2
          return (
            <g key={'l' + e.id} pointerEvents="none">
              <rect className="tfg-elb" x={x0} y={m.y - 11} width={w} height={15} rx={3} fill="#0b1220" opacity={0.9} />
              <text x={m.anchor === 'start' ? m.x + 2 : m.x} y={m.y} className="tfg-elt" textAnchor={m.anchor} fontSize={10} fill="#6ee7b7">{e.label}</text>
            </g>
          )
        })}

        <EndNode id="source" label="Claude Code" sub="request" />
        <EndNode id="sink" label="Anthropic" sub="provider" />

        {/* app / llm_ext steps (the span SDK) are not pipeline stages: they list in the step table, not in the flow */}
        {FLOW_COMPONENTS.filter((c) => LAYOUT.pos[c.id]).map((c) => (
          <FlowNode key={c.id} id={c.id} data={flow.info[c.id]} selected={selected === c.id}
            blocked={flow.blockedId === c.id} onSelect={onSelect} />
        ))}
      </svg>
      </div>
      <div className="text-[10px] font-mono text-gray-500"
        style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', columnGap: 16, rowGap: 6, marginTop: 8, fontSize: 10, color: '#6b7280' }}>
        {legend.map(([a, l]) => (
          <span key={a} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, whiteSpace: 'nowrap' }}>
            <span style={{ display: 'inline-block', width: 10, height: 10, borderRadius: 2, background: colorOf(a) + '33', border: `1px solid ${colorOf(a)}` }} />
            {l}
          </span>
        ))}
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, whiteSpace: 'nowrap' }}>
          <span style={{ display: 'inline-block', width: 10, height: 10, borderRadius: 2, border: '1px dashed #4b5563' }} />not active yet
        </span>
        <span style={{ whiteSpace: 'nowrap' }}>{isReq ? 'edge width = tokens flowing' : 'edge width = ran · glow = acted ÷ ran'}</span>
        {flow.blockedId && <span style={{ whiteSpace: 'nowrap', color: '#f87171' }}>blocked at {flow.info[flow.blockedId].comp.label}</span>}
      </div>
      <div className="tfg-catlegend" data-testid="tfg-catlegend" aria-label="Stage colours">
        {[['policy', 'Intake and policy'], ['observe', 'Run tracking'], ['guard', 'Guards'], ['safety', 'Safety'], ['compression', 'Compression'], ['cache', 'Cache'], ['io', 'Provider'], ['recording', 'Recording']].map(([g, l]) => (
          <span key={g}><i className={`tfg-sw tfg-c-${g}`} />{l}</span>
        ))}
      </div>
    </div>
  )
}
