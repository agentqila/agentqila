import React from 'react'
import { Link } from 'react-router-dom'
import { KIND_LABEL, KIND_MARK, LEVEL_MARK, LEVEL_TONE, badgeLine } from '../../ds/orgTree'

// Small shared pieces of the Organization page. The words and levels come from the server (Rust org_tree); these only draw
// them. A status is a mark AND a word, so colour is never the only signal (the dot in the tree carries the word as its
// text alternative).

export function StatusChip({ status, testid }) {
  if (!status) return null
  const level = status.level || 'none'
  return (
    <span data-testid={testid} title={status.rule || ''} data-level={level}
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 cc-text-label ${LEVEL_TONE[level] || LEVEL_TONE.none}`}>
      <span aria-hidden="true">{LEVEL_MARK[level] || LEVEL_MARK.none}</span>
      <span>{status.word}</span>
    </span>
  )
}

/** The dots drawn on a tree row: the mark carries the word as its text alternative (never colour alone). */
export function StatusDots({ status }) {
  if (!status) return null
  return (
    <span className="inline-flex items-center gap-1">
      {['budget', 'compliance', 'incidents', 'activity'].filter(k => status[k] && status[k].level !== 'none').map(k => (
        <span key={k} role="img" aria-label={status[k].word} title={status[k].word} data-level={status[k].level}
          className={`cc-text-label ${(LEVEL_TONE[status[k].level] || '').split(' ')[0]}`}>{LEVEL_MARK[status[k].level]}</span>
      ))}
    </span>
  )
}

export function KindMark({ kind }) {
  return <span aria-hidden="true" title={KIND_LABEL[kind] || kind} className="inline-block min-w-5 text-center cc-text-label text-gray-500">{KIND_MARK[kind] || ''}</span>
}

export function Tile({ label, value, testid }) {
  return (
    <div className="rounded-lg border border-white/10 px-3 py-2" data-testid={testid}>
      <div className="cc-text-label text-gray-500">{label}</div>
      <div className="text-lg font-semibold text-gray-100 tabular-nums">{value}</div>
    </div>
  )
}

export function Skeleton({ rows = 4, label = 'Loading' }) {
  return (
    <div role="status" aria-busy="true" aria-label={label} data-testid="org-tree-skeleton" className="space-y-2">
      {Array.from({ length: rows }, (_, i) => <div key={i} className="h-7 rounded bg-white/[0.04] animate-pulse" />)}
    </div>
  )
}

export function OverviewPanel({ data, onSelect }) {
  const c = data.counts || {}
  const st = data.status || {}
  return (
    <div className="space-y-4" data-testid="org-tab-overview">
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
        <Tile label="Workspaces" value={c.workspaces ?? 0} testid="org-count-workspaces" />
        <Tile label="People (seats)" value={c.people ?? 0} testid="org-count-people" />
        <Tile label="Open incidents" value={c.issues ?? 0} testid="org-count-issues" />
        <Tile label="Departments" value={(data.facts || []).find(f => f.label === 'Departments')?.value ?? '—'} testid="org-count-departments" />
      </div>
      <div className="flex flex-wrap gap-2" aria-label="Status">
        <StatusChip status={st.budget} testid="org-status-budget" />
        <StatusChip status={st.compliance} testid="org-status-compliance" />
        <StatusChip status={st.incidents} testid="org-status-incidents" />
      </div>
      {(data.children || []).length > 0 && (
        <section aria-label="Inside this node">
          <h3 className="text-xs font-semibold text-gray-300 mb-1">Inside</h3>
          <ul className="divide-y divide-white/5 rounded-lg border border-white/10">
            {data.children.map(ch => (
              <li key={ch.id} className="flex flex-wrap items-center gap-2 px-3 py-2 text-sm">
                <KindMark kind={ch.kind} />
                {ch.selectable ? <button type="button" data-testid={`org-inside-${ch.id}`} onClick={() => onSelect(ch.id)} className="text-cyan-300 hover:underline focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded">{ch.name}</button>
                  : <span className="text-gray-300">{ch.name}</span>}
                <span className="text-xs text-gray-500">{badgeLine({ kind: ch.kind, badges: ch.badges })}</span>
                <span className="ml-auto flex flex-wrap gap-1">{ch.status && <StatusDots status={ch.status} />}</span>
              </li>
            ))}
          </ul>
          {data.children_total > data.children.length && <p className="mt-1 text-xs text-gray-500">{data.children_total - data.children.length} more: open the tree to page through them.</p>}
        </section>
      )}
      {data.agents_note && <p className="text-sm text-gray-400 rounded-lg border border-dashed border-white/10 px-3 py-3" data-testid="org-agents-empty">{data.agents_note}</p>}
      <ul className="flex flex-wrap gap-3 text-xs" aria-label="Related pages">
        {(data.links || []).filter(l => l.to).map(l => <li key={l.to}><Link to={l.to} className="text-cyan-300 hover:underline">{l.label}</Link></li>)}
      </ul>
    </div>
  )
}
