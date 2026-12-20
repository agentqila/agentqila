// Pure helpers for the run Context tab's "Context quality" section. Input is the /api/runs/{id}/context payload
// (prompt.by_source = AQ content per source of the shown request, strategies = what each compression strategy removed).
// The quality score, its reasons and where key material sits are not recorded; only sizes and removals are real.
import { num, arr } from '../runsShared.js'

/** Section of the window a source kind belongs to. Tool definitions are not telemetry pieces, so they have no row here. */
export function sectionOfKind(kind) {
  if (kind === 'system') return 'system'
  if (kind === 'history') return 'history'
  if (kind === 'tool' || kind === 'mcp') return 'tool_results'
  return 'other'
}

const SECTIONS = [
  { id: 'system', name: 'System prompt', color: '#22D3EE' },
  { id: 'history', name: 'History', color: '#A78BFA' },
  { id: 'tool_results', name: 'Tool results', color: '#EAB308' },
  { id: 'other', name: 'Other sources', color: '#6b7280' },
]

/** Size per section from prompt.by_source ([{kind,name,content,pieces}]): tokens (AQ content), share and a note of piece counts. */
export function sizeSections(bySource) {
  const acc = new Map(SECTIONS.map((s) => [s.id, { ...s, content: 0, pieces: 0 }]))
  for (const s of arr(bySource)) {
    const x = acc.get(sectionOfKind(s.kind))
    x.content += num(s.content); x.pieces += num(s.pieces)
  }
  const total = [...acc.values()].reduce((t, x) => t + x.content, 0)
  const rows = [...acc.values()].filter((x) => x.content > 0 || x.id !== 'other').map((x) => ({
    id: x.id, name: x.name, color: x.color, content: x.content, pieces: x.pieces,
    pct: total > 0 ? Math.round((x.content / total) * 1000) / 10 : 0,
    note: x.pieces ? `${x.pieces.toLocaleString()} piece${x.pieces === 1 ? '' : 's'}` : 'none in this request',
  }))
  return { rows, total }
}

/** Rows of 'What compression removed': one per strategy that removed something, with its share of the removed total. */
export function removedRows(strategies, labels) {
  const l = labels || {}
  const list = arr(strategies).map((s) => ({
    key: s.component, label: l[s.component] || s.component, saved: num(s.saved), pct: num(s.pct),
    changed: num(s.changed), protectedN: num(s.protected), truncated: !!s.truncated,
  })).filter((s) => s.saved > 0)
  return { rows: list, total: list.reduce((t, s) => t + s.saved, 0) }
}

/** Header line: '62K removed, 31% of the original' needs the run's removed tokens and its distinct content. */
export function removedHeadline(savedTokens, savedPct) {
  const t = num(savedTokens)
  if (t <= 0) return 'Nothing removed'
  return savedPct == null ? `${t.toLocaleString()} removed` : `${t.toLocaleString()} removed, ${savedPct}% of the distinct content`
}

/** The three bands of the window, always the same structure; no key-item data means no markers. */
export const BANDS = [
  { id: 'start', name: 'Start band', label: 'Start' },
  { id: 'middle', name: 'Middle band', label: 'Middle (risk)' },
  { id: 'end', name: 'End band', label: 'End' },
]
