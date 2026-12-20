// Layered layout for the topology graph (pure JS, no dependency). Columns come from the model (node.col); inside a
// column nodes are ordered by neighbour position (barycentre sweeps) and stacked with a fixed gap, so two boxes never
// intersect. Column gutters are wide enough for an edge label, edge labels are placed greedily and dropped (shown on
// hover / selection instead) when they would collide with a node or another label.

export const PAD = 28
export const GAP_Y = 16
export const GUTTER = 116
export const LABEL_H = 16
const CHAR_W = 6.4

const overlap = (a, b, m = 0) => a.x < b.x + b.w + m && b.x < a.x + a.w + m && a.y < b.y + b.h + m && b.y < a.y + a.h + m
/** Pairs of rectangles {x,y,w,h,id} that intersect (margin m counts as touching). */
export function findOverlaps(rects, m = 0) {
  const out = []
  for (let i = 0; i < rects.length; i++) for (let j = i + 1; j < rects.length; j++) if (overlap(rects[i], rects[j], m)) out.push([rects[i].id, rects[j].id])
  return out
}
export const rectsIntersect = overlap

/** nodes: [{id, col, w, h}], edges: [{from,to}] -> {pos:{id:{x,y,w,h,col}}, width, height, colX:[{x,w}]} */
export function layoutGraph(nodes, edges, { pad = PAD, gap = GAP_Y, gutter = GUTTER, wrapH = 700, laneGap = 26 } = {}) {
  const cols = []
  for (const x of nodes) (cols[x.col] = cols[x.col] || []).push(x)
  for (let c = 0; c < cols.length; c++) if (!cols[c]) cols[c] = []
  const order = new Map()
  cols.forEach(col => col.forEach((x, i) => order.set(x.id, i)))
  const colOf = new Map(nodes.map(x => [x.id, x.col]))
  const nb = new Map(nodes.map(x => [x.id, []]))
  for (const e of edges) { if (e.from !== e.to && nb.has(e.from) && nb.has(e.to)) { nb.get(e.from).push(e.to); nb.get(e.to).push(e.from) } }
  // barycentre sweeps: keeps connected nodes near each other, which keeps edges short
  for (let sweep = 0; sweep < 4; sweep++) {
    const seq = sweep % 2 ? [...cols.keys()].reverse() : [...cols.keys()]
    for (const c of seq) {
      const col = cols[c]
      const bary = new Map(col.map(x => {
        const ns = nb.get(x.id).filter(id => id !== x.id)
        const rel = ns.map(id => order.get(id) / Math.max(1, cols[colOf.get(id)].length))
        return [x.id, rel.length ? rel.reduce((s, v) => s + v, 0) / rel.length : order.get(x.id) / Math.max(1, col.length)]
      }))
      col.sort((a, b) => bary.get(a.id) - bary.get(b.id) || order.get(a.id) - order.get(b.id))
      col.forEach((x, i) => order.set(x.id, i))
    }
  }
  // a tall column wraps into lanes (side by side) so the graph stays roughly as wide as it is tall
  const lanesOf = cols.map(col => {
    const total = col.reduce((sum, x) => sum + x.h, 0) + Math.max(0, col.length - 1) * gap
    const n = Math.max(1, Math.ceil(total / wrapH))
    const out = Array.from({ length: n }, () => [])
    let acc = 0
    const per = total / n
    for (const x of col) { const lane = Math.min(n - 1, Math.floor(acc / per)); out[lane].push(x); acc += x.h + gap }
    return out.filter(l => l.length)
  })
  const laneH = l => l.reduce((sum, x) => sum + x.h, 0) + Math.max(0, l.length - 1) * gap
  const maxH = lanesOf.reduce((m, ls) => ls.reduce((mm, l) => Math.max(mm, laneH(l)), m), 0)
  const pos = {}
  const colX = []
  let x = pad
  lanesOf.forEach((lanes, c) => {
    const w = lanes.reduce((m, l) => Math.max(m, l.reduce((mm, nd) => Math.max(mm, nd.w), 0)), 0)
    colX.push({ x, w: lanes.length * w + Math.max(0, lanes.length - 1) * laneGap })
    lanes.forEach((l, li) => {
      let y = pad + (maxH - laneH(l)) / 2
      for (const nd of l) { pos[nd.id] = { x: x + li * (w + laneGap), y, w: nd.w, h: nd.h, col: c, lane: li }; y += nd.h + gap }
    })
    x += colX[c].w + gutter
  })
  const width = Math.max(2 * pad, x - gutter + pad)
  return { pos, width, height: maxH + 2 * pad, colX, gutter }
}

/** Cubic path between two placed boxes: right-middle of the source to left-middle of the target; a self loop in the gutter. */
export function edgeGeometry(a, b) {
  const x1 = a.x + a.w; const y1 = a.y + a.h / 2
  if (a === b || (a.x === b.x && a.y === b.y)) {
    return { d: `M${x1} ${y1 - 8} C ${x1 + 38} ${y1 - 30}, ${x1 + 38} ${y1 + 30}, ${x1} ${y1 + 8}`, x1, y1, x2: x1, y2: y1, loop: true, bez: null }
  }
  const x2 = b.x; const y2 = b.y + b.h / 2
  const back = x2 <= x1
  const dx = back ? 70 : Math.max(40, (x2 - x1) / 2)
  const bez = [[x1, y1], [x1 + dx, y1], [x2 - dx, y2], [x2, y2]]
  return { d: `M${x1} ${y1} C ${bez[1][0]} ${bez[1][1]}, ${bez[2][0]} ${bez[2][1]}, ${x2} ${y2}`, x1, y1, x2, y2, loop: false, bez }
}
const bezAt = (p, t) => {
  const u = 1 - t
  return [u * u * u * p[0][0] + 3 * u * u * t * p[1][0] + 3 * u * t * t * p[2][0] + t * t * t * p[3][0],
    u * u * u * p[0][1] + 3 * u * u * t * p[1][1] + 3 * u * t * t * p[2][1] + t * t * t * p[3][1]]
}

/**
 * Edge label rectangles, placed in the gutter just before the target (so never on a node), heaviest edge first.
 * A label that cannot be placed without touching a node or an earlier label is left out (-> shown on hover/selection).
 * edges: [{id,from,to,count,text}] -> {placed:{id:{x,y,w,h}}, skipped:[id]}
 */
export function placeLabels(edges, pos, { gutter = GUTTER } = {}) {
  const nodeRects = Object.entries(pos).map(([id, p]) => ({ id, ...p }))
  const taken = []
  const placed = {}
  const skipped = []
  for (const e of [...edges].sort((a, b) => b.count - a.count || a.id.localeCompare(b.id))) {
    const a = pos[e.from]; const b = pos[e.to]
    if (!a || !b) continue
    const g = edgeGeometry(a, b)
    const w = Math.max(24, e.text.length * CHAR_W + 10)
    let cx; let cy
    if (g.loop) { cx = g.x1 + 38 + w / 2 - 4; cy = g.y1 } else {
      const tx = b.x - gutter / 2
      let best = [g.x2, g.y2]; let bd = Infinity
      for (let i = 1; i < 40; i++) { const pt = bezAt(g.bez, i / 40); const d = Math.abs(pt[0] - tx); if (d < bd) { bd = d; best = pt } }
      ;[cx, cy] = best
    }
    let ok = null
    for (const dy of [0, -LABEL_H, LABEL_H, -2 * LABEL_H, 2 * LABEL_H, -3 * LABEL_H, 3 * LABEL_H]) {
      const r = { x: cx - w / 2, y: cy + dy - LABEL_H / 2, w, h: LABEL_H }
      if (!nodeRects.some(nr => overlap(r, nr, 2)) && !taken.some(t => overlap(r, t, 2))) { ok = r; break }
    }
    if (ok) { placed[e.id] = ok; taken.push(ok) } else skipped.push(e.id)
  }
  return { placed, skipped }
}

// ── viewport (zoom / pan / fit) ──
export const MIN_K = 0.15
export const MAX_K = 3
const clampK = k => Math.min(MAX_K, Math.max(MIN_K, k))
/** Scale and offset that fit `bounds` {width,height} in a `size` {w,h} viewport (never zoomed in past 1). With `minK` the
 *  scale stops there (readable first): the graph is then anchored left and centred on its vertical middle, the rest is panned. */
export function fitView(bounds, size, margin = 12, minK = 0) {
  if (!bounds || !bounds.width || !size || !size.w || !size.h) return { k: 1, x: 0, y: 0 }
  const fit = Math.min(1, (size.w - 2 * margin) / bounds.width, (size.h - 2 * margin) / bounds.height)
  const k = clampK(Math.max(fit, minK))
  if (k > fit + 1e-9) return { k, x: margin, y: size.h / 2 - (bounds.height * k) / 2 }
  return { k, x: (size.w - bounds.width * k) / 2, y: Math.max(margin, (size.h - bounds.height * k) / 2) }
}
/** Zoom by factor f keeping the screen point (px,py) fixed. */
export function zoomAt(view, f, px, py) {
  const k = clampK(view.k * f)
  const r = k / view.k
  return { k, x: px - (px - view.x) * r, y: py - (py - view.y) * r }
}
export const panBy = (view, dx, dy) => ({ ...view, x: view.x + dx, y: view.y + dy })
/** The graph rectangle currently visible in a viewport (for the minimap). */
export const visibleRect = (view, size) => ({ x: -view.x / view.k, y: -view.y / view.k, w: size.w / view.k, h: size.h / view.k })
/** View centred on a placed box at the current zoom (select -> bring into view). */
export const centerOn = (view, box, size) => ({ ...view, x: size.w / 2 - (box.x + box.w / 2) * view.k, y: size.h / 2 - (box.y + box.h / 2) * view.k })
