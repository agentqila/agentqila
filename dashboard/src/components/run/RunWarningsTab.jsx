import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import WarningGroup from './WarningGroup'
import RunInjectionGroup from './RunInjectionGroup'
import { groupGuardEvents, LEVEL_KINDS } from '../../ds/guardGroups'
import { arr, num, fmtUsd, fmtWhen, runTabUrl, fetchJson, errText } from '../../runsShared'

/* Safety (was Warnings & guard): what warned or was acted on in this run (and its subagents), grouped, with where it fired.
   Totals are the Runs list numbers; groups are full counts from the server; only ids are shown, never prompt text. */
function Item({ runId, it }) {
  return (
    <li className="flex items-center gap-3 cc-text-label font-mono text-gray-400 flex-wrap">
      <span>{fmtWhen(it.time)}</span>
      {num(it.turn_seq) ? <Link to={runTabUrl(runId, 'timeline', { turn: it.turn_seq })} className="text-cyan-300 hover:underline">turn {num(it.turn_seq)}</Link> : <span>turn unknown</span>}
      {it.request_id ? <Link to={runTabUrl(runId, 'trace', { request: it.request_id })} className="text-cyan-300 hover:underline">request</Link> : null}
      {it.action ? <span className="text-gray-300">{it.action}</span> : null}
      {num(it.usd) ? <span title="cost effect recorded by the guard">{fmtUsd(it.usd)}</span> : null}
    </li>
  )
}

// One row per component or guard rule, collapsed: counts first, the events only when asked for. Events are grouped by turn
// (a turn with 26 warnings is one line, not 26), and a turn's requests open one level further down.
function groupByTurn(items) {
  const out = []
  for (const it of items) {
    const turn = num(it.turn_seq)
    const last = out[out.length - 1]
    if (last && last.turn === turn) { last.items.push(it); last.usd += num(it.usd); if (it.action) last.actions.add(it.action) } else out.push({ turn, items: [it], usd: num(it.usd), actions: new Set(it.action ? [it.action] : []) })
  }
  return out
}

function TurnLine({ runId, g }) {
  const [open, setOpen] = useState(false)
  const first = g.items[g.items.length - 1], last = g.items[0]
  return (
    <li className="cc-text-label font-mono text-gray-400">
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" onClick={() => setOpen(!open)} aria-expanded={open} className="w-4 text-gray-400 hover:text-white">{open ? '▾' : '▸'}</button>
        {g.turn ? <Link to={runTabUrl(runId, 'timeline', { turn: g.turn })} className="text-cyan-300 hover:underline">turn {g.turn}</Link> : <span>turn unknown</span>}
        <span className="text-gray-200">{g.items.length} × {[...g.actions].join(' / ') || 'event'}</span>
        <span>{fmtWhen(first.time)}{g.items.length > 1 ? ` – ${fmtWhen(last.time)}` : ''}</span>
        {g.usd ? <span title="cost effect recorded by the guard">{fmtUsd(g.usd)}</span> : null}
      </div>
      {open ? <ul className="ml-6 mt-1 space-y-1">{g.items.map((it, i) => <Item key={i} runId={runId} it={it} />)}</ul> : null}
    </li>
  )
}

function Row({ runId, row, subs }) {
  const [open, setOpen] = useState(false)
  const [more, setMore] = useState({ items: [], done: !row.component, error: null })
  const loadMore = () => {
    const offset = arr(row.items).length + more.items.length
    fetchJson(`/api/runs/${runId}/warnings/${encodeURIComponent(row.component)}?offset=${offset}&limit=50&subagents=${subs ? 1 : 0}`)
      .then((d) => setMore((m) => ({ items: [...m.items, ...arr(d.items)], done: !d.has_more, error: null })))
      .catch((e) => setMore((m) => ({ ...m, error: errText(e) })))
  }
  const shown = [...arr(row.items), ...more.items]
  const canMore = row.component && !more.done && num(row.count) > shown.length
  const turns = open ? groupByTurn(shown) : []
  return (
    <div className="border-b border-white/5 last:border-0" data-testid="warning-row">
      <button type="button" onClick={() => setOpen(!open)} aria-expanded={open} className="w-full flex items-center gap-3 py-2 px-2 text-xs font-mono hover:bg-white/5 text-left">
        <span className="w-4 text-gray-400">{open ? '▾' : '▸'}</span>
        <span className={`shrink-0 px-1.5 rounded cc-text-label font-bold uppercase !text-white ${row.kind === 'rule' ? 'bg-indigo-600' : 'bg-slate-600'}`}>{row.kind}</span>
        {row.notCounted ? <span className="shrink-0 cc-text-label text-gray-500" title="The Runs list counts this component under Guard, not under Warnings">not in Warnings</span> : null}
        <span className="text-white font-bold truncate min-w-0 flex-1" title={row.title}>{row.title}{row.sub ? <span className="ml-2 font-normal text-gray-500">{row.sub}</span> : null}</span>
        <span className="w-24 text-right text-amber-700" title="warned">{num(row.warned)} warned</span>
        <span className={`w-24 text-right ${num(row.blocked) ? 'text-red-600 font-bold' : 'text-gray-500'}`} title="blocked">{num(row.blocked)} blocked</span>
        <span className="w-28 text-right text-gray-500" title={row.peak ? 'The highest spend reached when this rule fired (not a sum)' : 'Cost effect recorded by the rule'}>{row.usd ? `${row.peak ? 'peak ' : ''}${fmtUsd(row.usd)}` : ''}</span>
      </button>
      {open ? (
        <div className="pl-8 pb-2">
          <div className="cc-text-label font-mono text-gray-500 mb-1">Newest first, one line per turn. Open a turn to see its requests.</div>
          <ul className="space-y-1">{turns.map((g, i) => <TurnLine key={i} runId={runId} g={g} />)}</ul>
          {canMore ? <button onClick={loadMore} className="mt-1 cc-text-label font-mono text-cyan-300 hover:underline">load older ({shown.length} of {num(row.count)})</button> : null}
          {more.error ? <div className="cc-text-label text-red-400 font-mono">{more.error}</div> : null}
          {!row.component && num(row.count) > shown.length ? <div className="cc-text-label text-gray-600 font-mono mt-1">showing the latest {shown.length} of {num(row.count)}</div> : null}
        </div>
      ) : null}
    </div>
  )
}

export default function RunWarningsTab({ runId }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [subs, setSubs] = useState(false)
  const [state, setState] = useState({ runId: null, data: null, error: null })
  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/warnings?subagents=${subs ? 1 : 0}`)
      .then((d) => { if (!dead) setState({ runId, data: d, error: null }) })
      .catch((e) => { if (!dead) setState((cur) => ({ runId, data: cur.runId === runId ? cur.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, debounced, subs])
  // The grouped guard events (kind, count, cost, occurrences) from the Guard endpoint; the strip above shows only the top one.
  const [filter, setFilter] = useState('all')
  const [gs, setGs] = useState({ runId: null, groups: [] })
  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/guard`)
      .then((g) => { if (!dead) setGs({ runId, groups: groupGuardEvents(g.events) }) })
      .catch(() => { if (!dead) setGs({ runId, groups: [] }) })
    return () => { dead = true }
  }, [runId, debounced])
  const groups = gs.runId === runId ? gs.groups : []
  const cur = state.runId === runId ? state : { data: null, error: null }
  const d = cur.data
  if (cur.error && !d) return <div className="text-xs text-red-400 font-mono">{cur.error}</div>
  if (!d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading warnings…</div>
  const t = d.totals || {}
  const u = d.ungrouped || {}
  const all = [
    ...arr(d.warnings).map((g) => ({ key: `c|${g.component}`, kind: 'component', notCounted: arr(d.scope && d.scope.not_in_warnings).includes(g.component), component: g.component, title: g.component, sub: '', warned: g.warned, blocked: g.blocked, count: g.requests, usd: 0, items: g.items })),
    ...arr(d.guard).map((g) => ({ key: `r|${g.rule_id}|${g.rule_version}|${g.action}`, kind: 'rule', title: g.rule_id, sub: `${g.rule_version ? `v${g.rule_version} · ` : ''}${g.action}`, warned: /block/i.test(g.action) ? 0 : g.count, blocked: /block/i.test(g.action) ? g.count : 0, count: g.count, usd: num(g.usd), peak: LEVEL_KINDS.includes(g.rule_id), items: g.items })),
  ]
  // Blocked first, then the loudest.
  const rows = all.filter((r) => filter === 'all' || num(r.blocked) > 0).sort((x, y) => (num(y.blocked) - num(x.blocked)) || (num(y.count) - num(x.count)))
  return (
    <div className="space-y-4">
      <RunInjectionGroup runId={runId} refresh={debounced} />
      <div className="flex items-center gap-3 flex-wrap cc-text-label font-mono text-gray-500">
        <span data-testid="warnings-total">
          {num(t.warnings)} request(s) with warnings · guard {num(t.guard_warnings)} warn / {num(t.guard_blocks)} block, {subs ? 'this run and its subagents' : 'this run only'}.
        </span>
        <label className="flex items-center gap-1.5 text-gray-300 cursor-pointer" title="A long run starts many subagents; their requests are counted separately from the main agent's own">
          <input type="checkbox" checked={subs} onChange={(e) => setSubs(e.target.checked)} data-testid="warnings-subagents" />
          Include subagents{num(d.scope && d.scope.subagent_runs) ? ` (${num(d.scope.subagent_runs)})` : ''}
        </label>
      </div>
      {d.scope && d.scope.family ? (
        <div className="cc-text-label font-mono text-gray-500" data-testid="warnings-reconcile">
          The Runs list shows {num(d.scope.family.warnings)} warnings and {num(d.scope.family.guard_warnings)} guard warn / {num(d.scope.family.guard_blocks)} block for this run with its subagents
          {num(d.scope.subagent_runs) ? <>: {num(d.scope.own.warnings)} from this run's own agent + {num(d.scope.family.warnings) - num(d.scope.own.warnings)} from {num(d.scope.subagent_runs)} subagents</> : null}.
          The rows below can add up to more than that: one request can fire several components, and the guard components ({(d.scope.not_in_warnings || []).join(', ')}) count under Guard, not Warnings.
        </div>
      ) : null}
      {groups.length ? (
        <details className="space-y-2" data-testid="guard-groups">
          <summary className="cursor-pointer text-xs font-mono font-bold text-gray-300">Guard warnings <span className="font-normal text-gray-500">— grouped by kind ({groups.length})</span></summary>
          <div className="space-y-2 mt-2">{groups.map((g) => <WarningGroup key={g.key} g={g} />)}</div>
        </details>
      ) : null}
      <div className="space-y-2">
        <div className="flex items-center gap-3 flex-wrap">
          <h2 className="text-xs font-mono font-bold text-gray-300">What fired <span className="font-normal text-gray-500">— a request can appear in more than one row</span></h2>
          <div className="ml-auto flex gap-1 cc-text-label font-mono" role="group" aria-label="Filter">
            {[['all', 'All'], ['blocked', 'Blocked only']].map(([id, label]) => (
              <button key={id} type="button" onClick={() => setFilter(id)} aria-pressed={filter === id}
                className={`px-2 py-0.5 rounded border ${filter === id ? 'border-cyan-400 text-white' : 'border-white/10 text-gray-400 hover:text-white'}`}>{label}</button>
            ))}
          </div>
        </div>
        <div className="glass-card p-1">
          {rows.length ? rows.map((r) => <Row key={`${subs}|${r.key}`} runId={runId} row={r} subs={subs} />) : <div className="text-xs text-gray-500 font-mono p-2">{filter === 'blocked' ? 'Nothing was blocked.' : 'None.'}</div>}
        </div>
        {num(u.warnings) > 0 ? <div className="cc-text-label font-mono text-gray-500">{num(u.warnings)} no trace rows recorded</div> : null}
        {num(u.guard_warnings) + num(u.guard_blocks) > 0 ? <div className="cc-text-label font-mono text-gray-500">{num(u.guard_warnings)} guard warn / {num(u.guard_blocks)} block not listed above (no rule recorded)</div> : null}
      </div>
      {d.truncated ? <div className="cc-text-label text-amber-300 font-mono">Very long run: only the newest guard events are listed; all counts above are complete.</div> : null}
    </div>
  )
}
