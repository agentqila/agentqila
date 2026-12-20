// Pure helpers for the Agent topology page (nodes and edges come from runsHeat.delegation).
import { fmtUsd } from '../runsShared.js'

export const EDGE_LABEL_TOP = 15
export const edgeId = e => `${e.from}>${e.to}`

/** 'LIVE . $3.10' / '$3.10': the money line inside a node. */
export function nodeMoney(node) {
  return `${node && node.live ? 'LIVE · ' : ''}${fmtUsd(node ? node.cost : 0)}`
}

/** '310 calls . $0.61' (+ failed): the label of an edge. A delegation is one call of the subagent tool. */
export function edgeLabel(e) {
  const c = e.count
  return `${c} ${c === 1 ? 'call' : 'calls'} · ${fmtUsd(e.cost)}${e.failed ? ` · ${e.failed} failed` : ''}`
}

/** Ids of the edges that get a text label: the busiest `top`, plus the selected node's; all when showAll. */
export function labelledEdgeIds(edges, { top = EDGE_LABEL_TOP, selectedId = '', showAll = false } = {}) {
  const list = Array.isArray(edges) ? edges : []
  if (showAll) return new Set(list.map(edgeId))
  const out = new Set([...list].sort((a, b) => b.count - a.count || edgeId(a).localeCompare(edgeId(b))).slice(0, top).map(edgeId))
  if (selectedId) for (const e of list) if (e.from === selectedId || e.to === selectedId) out.add(edgeId(e))
  return out
}

/** Stroke width from the call count: 1.5 to 7, as in the wireframe (thickness = calls). */
export function edgeWidth(count, maxCount) {
  const m = Math.max(1, maxCount || 1)
  return Math.round((1.5 + 5.5 * Math.min(1, Math.max(0, count) / m)) * 10) / 10
}

/** The run to open the execution graph of for a node: the first run of an edge that touches it, or ''. */
export function runForNode(node, edges) {
  if (!node) return ''
  const e = (Array.isArray(edges) ? edges : []).find(x => (x.from === node.id || x.to === node.id) && x.runIds && x.runIds.length)
  return e ? e.runIds[0] : ''
}
