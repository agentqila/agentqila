/* Run source: the words the run page and Compare say about how a run came in and what it does not carry. The list and the
   causes are the server's (GET /api/runs/{id} -> run_source, execution_summary); this file only selects and phrases. Pure. */

const arr = (v) => (Array.isArray(v) ? v : [])

/** The run tab id -> the surface names the server uses in run_source.not_carried. */
export const TAB_SURFACES = {
  timeline: ['Timeline'], turns: ['Turns'], heatmap: ['Heat'], health: ['Timeline'], advisor: ['Advisor'], agents: ['Agents'],
  trace: ['Trace'], spans: ['Spans', 'Trace'], context: ['Context'], quality: ['Quality'], warnings: ['Warnings'], lineage: ['Context'],
}

export const REASON_LABEL = {
  by_design_privacy: 'by design (privacy)', not_uploaded: 'not uploaded', not_applicable: 'not applicable to this source',
}

const SOURCE_WORD = { proxy: 'the proxy', embedded: 'the embedded SDK', hybrid: 'both the proxy and the embedded SDK', gateway: 'the gateway' }

/** The entries of `run_source.not_carried` that belong to `tab` (all of them for 'overview'). */
export function notCarriedFor(src, tab) {
  const list = arr(src && src.not_carried)
  if (tab === 'overview') return list
  const want = TAB_SURFACES[tab] || []
  return list.filter((e) => want.includes(e.surface))
}

/** The one-line source chip text: where the run came in; '' when the server did not say. */
export function sourceLine(src) {
  if (!src || !src.path) return ''
  const w = SOURCE_WORD[src.path] || src.path
  const n = arr(src.not_carried).length
  if (src.path === 'embedded' || src.path === 'hybrid') {
    return n ? `Recorded by ${w}: ${n} surface${n === 1 ? '' : 's'} below carry less than a proxy run, with the reason given.` : `Recorded by ${w}: this run carries every fact the pages read.`
  }
  return `Recorded by ${w}.`
}

/** The notice for a tab: {show, title, items}. Shown for embedded and hybrid runs, and for any run that lacks something. */
export function noticeFor(src, tab) {
  if (!src || !src.path) return { show: false, title: '', items: [] }
  const items = notCarriedFor(src, tab).map((e) => ({ ...e, reasonLabel: REASON_LABEL[e.reason] || e.reason }))
  const embedded = src.path === 'embedded' || src.path === 'hybrid'
  return { show: embedded || items.length > 0, title: sourceLine(src), items, emptyBecause: items.length > 0 }
}

/** The structure figures of `execution_summary`; null when the run has no execution tree (nothing is invented). */
export function structureOf(summary) {
  const s = summary || {}
  if (!s.available || !(s.nodes > 0)) return null
  return {
    nodes: s.nodes, failed: s.failed || 0, recovered: s.recovered_failures || 0, approvalsPending: s.approvals_pending || 0,
    coverage: typeof s.coverage_ratio === 'number' ? Math.round(s.coverage_ratio * 100) : null,
  }
}

/** One line for the run header: "7 nodes, 1 failed, 1 recovered, 0 approvals pending, 100% covered". */
export function structureLine(summary) {
  const s = structureOf(summary)
  if (!s) return ''
  const parts = [`${s.nodes} node${s.nodes === 1 ? '' : 's'}`, `${s.failed} failed`, `${s.recovered} recovered`,
    `${s.approvalsPending} approval${s.approvalsPending === 1 ? '' : 's'} pending`]
  if (s.coverage !== null) parts.push(`${s.coverage}% covered`)
  return parts.join(', ')
}
