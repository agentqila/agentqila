import React, { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import Guide from '../ds/Guide'
import NoData from '../ds/NoData'
import TurnDetail from './TurnDetail'
import useRunJson from './useRunJson'
import useDebugProbe from './useDebugProbe'
import { arr, fmtUsd, fmtTokens, fmtWhen, runTabUrl } from '../../runsShared'
import { fmtMsFine } from '../../traceTiming'
import { capRows, nextShown, LIST_CAP } from '../../ds/viewCap'
import { TURN_KIND_LABEL, TURN_SORTS, agentText, buildTurnRows, filterRequests, guardText, hasFilter,
  previousTurn, qualityMark, sortTurnRows, turnFilter, turnsGuide } from '../../ds/runTurns'
import { TURN_LEGEND, TURN_VIEWS, cleanTurnView, filterBannerText, heldByTurn, heldText, latencyPcts, shownOfText, sortSentence, turnActions, turnViewFlags } from '../../ds/runTurnsView'
import { agentRowLabel } from '../../ds/runHeat'
import useTableFilter from '../ds/TableFilter'

const QUALITY_CLASS = { low: 'text-red-400 font-bold', warn: 'text-yellow-400', ok: 'text-gray-400', none: 'text-gray-600' }
const KIND_CLASS = { human: 'bg-cyan-500/10 text-cyan-300', agent: 'bg-orange-500/10 text-orange-300', unclassified: 'bg-white/5 text-gray-400', setup: 'bg-white/5 text-gray-400' }
const COLS = 12

/* Banner for a filter that came from a heatmap cell: names the agent and the window, and links back to the heatmap. */
function FilterBanner({ runId, filter, onClear }) {
  const agents = useRunJson(runId, `/api/runs/${runId}/agents`)
  const a = filter.agent ? arr(agents.data && agents.data.agents).find((x) => x.run_id === filter.agent) : null
  const label = filter.agent ? (a ? agentRowLabel(a).replace(' (live)', '') : `agent ${filter.agent.slice(0, 8)}`) : 'All agents'
  return (
    <div className="text-cyan-300" data-testid="turn-filter">
      Filtered from the heatmap: {filterBannerText(label, filter.from, filter.to)}{' '}
      <Link to={runTabUrl(runId, 'heatmap')} className="underline">Back to heatmap →</Link>{' '}
      <button type="button" onClick={onClear} className="underline">Clear filter</button>
    </div>
  )
}

/* Turns tab: one row per turn from /requests and /timeline (fetched only while this tab is open). Rows sort by clicking a
   column title, cap at 100 with 'Show more', and expand to the calls in the turn, the per-call tabs and the row actions.
   View toggle: Secured hides prompt titles and content links, Debug adds raw ids. Filters (agent, from, to) come from the URL,
   set by the heatmap cells. Held comes from the live /v1/debug/paused list; evaluation, data classes and quality are not
   recorded yet and say so (NoData). */
export default function RunTurnsTab({ runId }) {
  const [params, setParams] = useSearchParams()
  const filter = turnFilter((k) => params.get(k))
  // The inner Normal / Secured / Debug mode is ?mode= (the older ?view= value is still read); ?view= is the Events / Table switch of the Turns tab.
  const view = cleanTurnView(params.get('mode') || params.get('view'))
  const flags = turnViewFlags(view)
  const reqs = useRunJson(runId, `/api/runs/${runId}/requests`)
  const tl = useRunJson(runId, `/api/runs/${runId}/timeline?order=desc`)
  const probe = useDebugProbe()
  const [sort, setSort] = useState({ key: 'seq', dir: 'desc' })
  const [shown, setShown] = useState(LIST_CAP)
  const [open, setOpen] = useState(null)
  const [compare, setCompare] = useState({})

  const filtered = hasFilter(filter)
  const all = useMemo(() => {
    if (!reqs.data) return null
    return buildTurnRows({ requests: filterRequests(arr(reqs.data.requests), filter), turns: arr(tl.data && tl.data.turns),
      rootRunId: runId, filtered })
  }, [reqs.data, tl.data, runId, filtered, filter.agent, filter.from, filter.to]) // eslint-disable-line react-hooks/exhaustive-deps
  const rows = useMemo(() => (all ? sortTurnRows(all, sort.key, sort.dir) : []), [all, sort])
  // Titles are searchable only where they are shown (not in the Secured view); a new list identity re-runs the filter when the view changes.
  const searchRows = useMemo(() => rows.slice(), [rows, flags.showTitle]) // eslint-disable-line react-hooks/exhaustive-deps
  const f = useTableFilter(searchRows, [(r) => `#${r.seq}`, (r) => (r.seq ? String(r.seq) : 'pre'), (r) => TURN_KIND_LABEL[r.kind], (r) => (flags.showTitle ? r.title : ''),
    agentText, (r) => r.models, guardText, (r) => fmtWhen(r.startedAt)], { noun: 'turn' })
  const familyIds = useMemo(() => new Set([runId, ...arr(reqs.data && reqs.data.requests).map((r) => r.run_id).filter(Boolean)]), [reqs.data, runId])
  const held = useMemo(() => heldByTurn(probe.paused, familyIds), [probe.paused, familyIds])

  const clearFilter = () => { const p = new URLSearchParams(params); ['agent', 'from', 'to'].forEach((k) => p.delete(k)); setParams(p) }
  const setView = (v) => { const p = new URLSearchParams(params); if (['secured', 'debug'].includes(p.get('view'))) p.delete('view'); if (v === 'normal') p.delete('mode'); else p.set('mode', v); setParams(p, { replace: true }) }
  const setSortKey = (key) => setSort((s) => (s.key === key ? { key, dir: s.dir === 'desc' ? 'asc' : 'desc' } : { key, dir: key === 'agent' ? 'asc' : 'desc' }))

  if (reqs.error && !reqs.data) return <div className="text-xs text-red-400 font-mono">{reqs.error}</div>
  if (!all) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading turns…</div>
  const g = turnsGuide(all)
  const cap = capRows(f.shown, shown)
  const truncated = !!(reqs.data && reqs.data.truncated)
  const heldNowTotal = [...held.values()].reduce((a, b) => a + b, 0)
  const sortable = (key, label, cls = '') => (
    <th className={`pr-3 ${cls}`} aria-sort={sort.key === key ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none'}>
      <button type="button" onClick={() => setSortKey(key)} className={`font-normal hover:text-white ${sort.key === key ? 'text-cyan-300 font-bold' : ''}`}
        aria-label={`Sort by ${label}${sort.key === key ? `, now ${sort.dir === 'asc' ? 'ascending' : 'descending'}` : ''}`}>
        {label}{sort.key === key ? (sort.dir === 'asc' ? ' (asc)' : ' (desc)') : ''}
      </button>
    </th>
  )
  return (
    <div className="space-y-3">
      <div className="glass-card p-3">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] font-mono text-gray-400">
          <span role="group" aria-label="View" className="flex items-center gap-1" data-testid="turn-views">
            View:
            {TURN_VIEWS.map((v) => (
              <button key={v.id} type="button" onClick={() => setView(v.id)} aria-pressed={view === v.id} title={v.desc}
                className={`px-1.5 py-0.5 rounded ${view === v.id ? 'bg-cyan-500/20 text-cyan-300' : 'hover:text-white'}`}>{v.label}</button>
            ))}
          </span>
          <span data-testid="view-desc">{flags.desc}</span>
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] font-mono text-gray-400">
          <span><strong className="text-white">{all.length}</strong> turn{all.length === 1 ? '' : 's'}{filtered ? ' in this filter' : ''} · one row per turn, <span data-testid="shown-of">{shownOfText(cap.rows.length, rows.length)}</span></span>
          <span role="group" aria-label="Sort turns" className="flex items-center gap-1">
            Sort:
            {TURN_SORTS.map((s) => (
              <button key={s.id} type="button" onClick={() => setSortKey(s.id)} aria-pressed={sort.key === s.id}
                className={`px-1.5 py-0.5 rounded ${sort.key === s.id ? 'bg-white/10 text-cyan-300' : 'hover:text-white'}`}>
                {s.label}{sort.key === s.id ? (sort.dir === 'desc' ? ' ↓' : ' ↑') : ''}
              </button>
            ))}
          </span>
          <span data-testid="sort-sentence">{sortSentence(sort.key, sort.dir)}</span>
          {probe.state === 'ok' ? <span className={heldNowTotal ? 'text-amber-300' : ''}>{heldNowTotal} held in debug now</span> : null}
        </div>
        {filtered ? <div className="mt-2 text-[11px] font-mono"><FilterBanner runId={runId} filter={filter} onClear={clearFilter} /></div> : null}
        <Guide answers="What each turn cost, who ran it and whether the guard or quality flagged it."
          watch="Blocked or errored requests, LOW-Q turns, and a cost or latency far above the other turns."
          healthy={g.healthy} action={g.healthy ? null : { label: `Review ${g.summary}`, to: runTabUrl(runId, 'warnings') }} />
      </div>
      {reqs.error ? <div className="text-xs text-red-400 font-mono">Refresh failed: {reqs.error}</div> : null}
      {truncated ? <div className="text-[10px] font-mono text-amber-300">Very large run: only the latest requests are listed, so tokens and latency of older turns are partial.</div> : null}
      {!rows.length ? <div className="glass-card p-4 text-xs text-gray-500 font-mono text-center">{filtered ? 'No turns match this filter.' : 'No requests recorded for this run yet.'}</div> : (
        <div className="glass-card p-3 overflow-x-auto">
          {f.bar ? <div className="mb-2">{f.bar}</div> : null}
          <table className="w-full text-xs font-mono">
            <thead>
              <tr className="text-gray-500 text-left border-b border-white/5">
                {sortable('seq', 'Turn', 'py-1')}{sortable('agent', 'Agent')}<th className="pr-3">Model</th>
                {sortable('cost', 'Cost', 'text-right')}{sortable('tokens', 'Tokens in / out', 'text-right')}
                {sortable('latency', 'Latency', 'text-right')}{sortable('quality', 'Quality')}
                <th className="pr-3" title="Deterministic rules and judge score">Evaluation</th>
                {sortable('warnings', 'Guard')}<th className="pr-3">Data classes</th><th className="pr-3">Held</th><th>Next step</th>
              </tr>
            </thead>
            <tbody>
              {cap.rows.map((r) => {
                const q = qualityMark(r.quality)
                const prev = previousTurn(all, r.seq)
                const isOpen = open === r.seq
                const acts = turnActions(r, { runId, hasPrev: !!prev, urlOf: runTabUrl })
                const next = acts.find((a) => a.primary) || acts[0]
                const h = heldText(r, held.get(r.seq) || 0)
                return (
                  <React.Fragment key={r.seq}>
                    <tr className={`border-b border-white/5 text-gray-300 align-top ${isOpen ? 'bg-cyan-500/[0.04]' : ''}`} data-testid="turn-row">
                      <td className="py-1.5 pr-3 max-w-[18rem]">
                        <button type="button" aria-expanded={isOpen} onClick={() => setOpen(isOpen ? null : r.seq)} className="text-left" aria-label={`Turn ${r.seq || 'before the first'}, ${isOpen ? 'hide' : 'show'} calls`}>
                          <span className="font-bold text-white">#{r.seq ? r.seq : 'pre'}</span>{' '}
                          <span className={`px-1.5 rounded text-[10px] ${KIND_CLASS[r.kind]}`}>{TURN_KIND_LABEL[r.kind]}</span>
                          <span className="text-cyan-300 text-[10px]"> {isOpen ? 'Hide calls' : 'Calls'}</span>
                        </button>
                        <div className="text-[10px] text-gray-500">{fmtWhen(r.startedAt)}</div>
                        {r.title && flags.showTitle ? <div className="truncate text-gray-400" title={r.title}>{r.title}</div> : null}
                        {r.title && !flags.showTitle ? <div className="text-[10px] text-gray-600">title hidden in Secured view</div> : null}
                      </td>
                      <td className="pr-3 whitespace-nowrap">{agentText(r)}</td>
                      <td className="pr-3 max-w-[10rem] truncate" title={r.models.join(', ')}>{r.models.length ? r.models.map((m) => m.replace('claude-', '')).join(', ') : '-'}</td>
                      <td className="pr-3 text-right whitespace-nowrap">{r.costApprox ? '≈ ' : ''}{fmtUsd(r.cost)}</td>
                      <td className="pr-3 text-right whitespace-nowrap">{fmtTokens(r.tokensIn)} / {fmtTokens(r.tokensOut)}</td>
                      <td className="pr-3 text-right whitespace-nowrap">{(() => { const lp = latencyPcts(r); return lp ? `P50 ${fmtMsFine(lp.p50)} / P95 ${fmtMsFine(lp.p95)}` : 'needs data' })()}</td>
                      <td className={`pr-3 whitespace-nowrap ${QUALITY_CLASS[q.tone]}`} data-testid="turn-quality">{q.tone === 'none' ? <NoData id="rt-quality" compact /> : q.text}</td>
                      <td className="pr-3 whitespace-nowrap"><NoData id="rt-evaluation" compact /></td>
                      <td className={`pr-3 whitespace-nowrap ${r.blocked ? 'text-red-400' : r.warned ? 'text-yellow-300' : 'text-gray-500'}`}>
                        {guardText(r)}{r.errors ? ` · ${r.errors} error${r.errors === 1 ? '' : 's'}` : ''}
                      </td>
                      <td className="pr-3 whitespace-nowrap"><NoData id="rt-data-classes" compact /></td>
                      <td className={`pr-3 whitespace-nowrap ${h ? 'text-amber-300 font-bold' : 'text-gray-600'}`} title={probe.state === 'ok' ? 'Live list of requests held by debug mode' : 'Debug mode is off or not readable: no live holds. Past holds are not stored.'}>{h || '-'}</td>
                      <td className="whitespace-nowrap">
                        {next.kind === 'link'
                          ? <Link to={next.to} className="text-cyan-300 hover:underline">{next.label}</Link>
                          : <button type="button" onClick={() => { setOpen(r.seq); if (next.id === 'compare') setCompare((c) => ({ ...c, [r.seq]: true })) }} className="text-cyan-300 hover:underline">{next.label}</button>}
                      </td>
                    </tr>
                    {isOpen ? (
                      <TurnDetail runId={runId} row={r} prev={prev} flags={flags} actions={acts} colSpan={COLS}
                        compareOpen={!!compare[r.seq]} onToggleCompare={() => setCompare((c) => ({ ...c, [r.seq]: !c[r.seq] }))} />
                    ) : null}
                  </React.Fragment>
                )
              })}
            </tbody>
          </table>
          {cap.hidden > 0 ? (
            <button type="button" onClick={() => setShown(nextShown)} className="mt-2 text-[11px] font-mono text-cyan-300 hover:underline" data-testid="show-more-turns">
              Show more ({cap.hidden} more turns)
            </button>
          ) : null}
          <div className="mt-3 space-y-0.5 text-[10px] font-mono text-gray-500" data-testid="turn-legend">
            {TURN_LEGEND.map((l) => <div key={l}>{l}</div>)}
          </div>
          <details className="mt-2 text-[10px] font-mono text-gray-500">
            <summary className="cursor-pointer text-gray-400">Not recorded yet: quality, evaluation, data classes, past holds</summary>
            <div className="mt-1 space-y-2">
              <NoData id="rt-quality" /><NoData id="rt-evaluation" /><NoData id="rt-data-classes" /><NoData id="rt-held-history" />
            </div>
          </details>
        </div>
      )}
    </div>
  )
}
