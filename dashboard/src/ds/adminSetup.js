// The "How it fits together" guide of the Admin console home. Pure (node --test). The table (the recommended setup order, and per page what it
// depends on and what it feeds) comes from the Rust core through GET /api/admin/flow (cc-policy::admin_flow); this file only joins it to
// the viewer's nav and to the states that were read. A page appears only when the viewer's console nav has that row (`sections` is the nav the
// sidebar draws, already filtered by mode, role and role view), so the guide never links to a page the sidebar hides; a dependency the viewer
// has no row for is shown as plain text. A state is shown only for a step with a signal whose read worked: no read, no state.

const arr = (x) => (Array.isArray(x) ? x : [])

/** The rows of a console nav by page key. */
export function navRows(sections) {
  const rows = new Map()
  // a row that stands for a set of in-page tabs (Instance settings) also stands for each tab's page: the guide and the done chips keep every page
  for (const s of arr(sections)) for (const i of arr(s.items)) if (i && i.key && !i.hidden && !rows.has(i.key)) rows.set(i.key, i)
  for (const s of arr(sections)) for (const i of arr(s.items)) for (const t of arr(i && !i.hidden ? i.tabs : [])) if (t && t.key && !rows.has(t.key)) rows.set(t.key, { ...t, scope: i.scope })
  return rows
}

/** done / todo / attention from the status of a System map node; null when the node is missing or unknown (no chip, never "fine"). */
export function stepState(signal, mapNodes) {
  if (!signal || !mapNodes) return null
  const n = mapNodes[signal]
  const st = n && n.status
  if (st === 'on') return { kind: 'done', tone: 'ok', text: 'Done' }
  if (st === 'off' || st === 'idle') return { kind: 'todo', tone: 'warn', text: 'Not done' }
  if (st === 'degraded' || st === 'error') return { kind: 'attention', tone: 'bad', text: 'Needs attention' }
  return null
}

/** {node id -> node} of a GET /api/system/map answer; {} when it could not be read. */
export function mapNodesOf(map) {
  const out = {}
  if (map && map.ok !== false) for (const l of arr(map.layers)) for (const n of arr(l.nodes)) if (n && n.id) out[n.id] = n
  return out
}

const linkOf = (l, rows) => {
  const row = l && l.page ? rows.get(l.page) : null
  return { label: l.label, to: row ? row.to : null }   // a console page the viewer has gets a link; everything else is text
}

/**
 * The guide for a nav: [{n, id, title, unlocks, state, pages: [{key, label, to, why, needs: [{label, to}], feeds: [{label, to}]}]}], in the
 * recommended order; a step none of whose pages the viewer has is dropped. `flow` is the body of GET /api/admin/flow; null or not ok: [].
 */
export function guideModel(flow, sections, mapNodes = {}) {
  if (!flow || flow.ok === false) return []
  const rows = navRows(sections)
  const byPage = new Map(arr(flow.pages).map(p => [p.page, p]))
  return arr(flow.steps).map(s => {
    const pages = arr(s.pages).filter(k => rows.has(k)).map(k => {
      const row = rows.get(k)
      const f = byPage.get(k) || {}
      return { key: k, label: row.label, to: row.to, why: f.why || '', needs: arr(f.depends_on).map(l => linkOf(l, rows)), feeds: arr(f.feeds).map(l => linkOf(l, rows)) }
    })
    return { n: s.n, id: s.id, short: s.short || s.title, icon: s.icon || null, title: s.title, unlocks: s.unlocks, state: stepState(s.signal, mapNodes), pages }
  }).filter(s => s.pages.length)
}

/** The text of a step's tooltip, and the same as one sentence for the chip's aria-label (the tooltip itself is visual only). */
export function stepTip(step) {
  const pages = step.pages.map(p => p.label)
  const state = step.state ? step.state.text : 'No status signal'
  return { title: `${step.n}. ${step.title}`, state, unlocks: step.unlocks, pages, label: `Step ${step.n}: ${step.title}. ${state}. Unlocks: ${step.unlocks} Pages: ${pages.join(', ')}.` }
}

/** The step open first: the first one that is not done (needs attention counts as not done), else the first. */
export function firstOpenStep(steps) {
  const list = arr(steps)
  const open = list.find(s => !s.state || s.state.kind !== 'done')
  return (open || list[0] || {}).id || null
}
