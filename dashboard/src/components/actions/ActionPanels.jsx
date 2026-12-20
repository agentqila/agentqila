import React, { useCallback, useEffect, useState } from 'react'
import { fetchJson, errText } from '../../runsShared'
import ActionCard from './ActionCard'
import {
  arr, topActions, visibleActions, belowRows, belowPill, escalatedFrom, openCount, TABS, KINDS, kindLabel, LEVEL_LABEL,
} from '../../ds/actionCard'

/* The Action Center's three mounts (decision record 2026-11-29-action-center):
   - ActionsStrip: "Top 3 actions for you" on the Overview (the server's push set of the viewer's level);
   - RunNextActions: a run's own actions above the Advisor content of the run's Next group;
   - ActionsListView: the full list at a level (level picker, kind dropdown, tabs, escalated to you, below you). Mounted on the Actions
     page (key control-tower: LocalControlTower, and the shared workspace /monitor roll-up).
   All three only render what GET /api/actions and GET /api/runs/{id}/actions return. */

function useActions(url, refreshKey) {
  const [state, setState] = useState({ data: null, error: null })
  const [n, setN] = useState(0)
  useEffect(() => {
    let dead = false
    fetchJson(url)
      .then((d) => { if (!dead) setState({ data: d, error: null }) })
      .catch((e) => { if (!dead) setState((cur) => ({ data: cur.data, error: errText(e) })) })
    return () => { dead = true }
  }, [url, refreshKey, n])
  return [state, useCallback(() => setN((v) => v + 1), [])]
}

const daysOf = (d) => ({ snooze: d && d.snooze_days, verify: d && d.verify_after_days })
const Unavailable = ({ error }) => <div className="cc-text-meta font-mono text-red-400" role="alert">Could not load actions: {error}</div>

/** Overview strip: the three actions that matter most for the viewer, each a compact card. */
export function ActionsStrip({ refreshKey, onCount }) {
  const [{ data, error }, reload] = useActions('/api/actions', refreshKey)
  useEffect(() => { if (onCount) onCount(openCount(data)) }, [data, onCount])
  const top = topActions(data)
  return (
    <section className="glass-card p-3" data-testid="actions-strip" aria-label="Top 3 actions for you">
      <h2 className="text-sm font-bold text-white">Top 3 actions for you</h2>
      {error && !data ? <Unavailable error={error} /> : null}
      {!data && !error ? <div className="cc-text-meta font-mono text-cyan-400 animate-pulse mt-1">Loading…</div> : null}
      {data && !top.length ? <div className="cc-text-meta font-mono text-gray-400 mt-1" data-testid="actions-empty">Nothing needs you right now.</div> : null}
      <div className="grid gap-2 mt-2 md:grid-cols-3">
        {top.map((a) => <ActionCard key={a.id} action={a} days={daysOf(data)} compact onChanged={reload} />)}
      </div>
      {data && arr(data.partial).length ? <div className="cc-text-label font-mono text-gray-500 mt-2">Partial: {arr(data.partial).join(', ')} not read</div> : null}
    </section>
  )
}

/** The run's own actions (one place: no levels), ranked; empty is said, not hidden. */
export function RunNextActions({ runId }) {
  const [{ data, error }, reload] = useActions(`/api/runs/${encodeURIComponent(runId)}/actions`, runId)
  const list = arr(data && data.actions)
  return (
    <section className="space-y-2" data-testid="run-actions" aria-label="Actions for this run">
      <h2 className="text-sm font-bold text-white">Actions for this run</h2>
      {error && !data ? <Unavailable error={error} /> : null}
      {!data && !error ? <div className="cc-text-meta font-mono text-cyan-400 animate-pulse">Loading…</div> : null}
      {data && !list.length ? <div className="cc-text-meta font-mono text-gray-400" data-testid="run-actions-empty">No actions for this run.</div> : null}
      {list.map((a) => <ActionCard key={a.id} action={a} days={daysOf(data)} runId={runId} onChanged={reload} />)}
      {data && arr(data.partial).length ? <div className="cc-text-label font-mono text-gray-500">Partial: {arr(data.partial).join(', ')} not read</div> : null}
    </section>
  )
}

/** The list at a level. A local install has no levels (the picker is absent); a shared install offers up to the viewer's. */
export function ActionsListView({ refreshKey }) {
  const [level, setLevel] = useState('')
  const [kind, setKind] = useState('')
  const [tab, setTab] = useState('open')
  const url = level ? `/api/actions?level=${encodeURIComponent(level)}` : '/api/actions'
  const [{ data, error }, reload] = useActions(url, refreshKey)
  const levels = arr(data && data.levels)
  const counts = (data && data.counts) || {}
  const shown = visibleActions(data, { tab, kind })
  const escalated = shown.filter((a) => a.escalated_in)
  const list = shown.filter((a) => !a.escalated_in)
  const below = belowRows(data)
  return (
    <section className="space-y-3" data-testid="actions-list" aria-label="Actions">
      <div className="flex flex-wrap items-center gap-3">
        {levels.length > 1 ? (
          <label className="cc-text-meta font-mono text-gray-300">Level{' '}
            <select value={(data && data.level) || ''} onChange={(e) => setLevel(e.target.value)}
              className="cc-text-meta font-mono bg-black/40 border border-white/20 rounded px-1 py-1 text-gray-100">
              {levels.map((l) => <option key={l} value={l}>{LEVEL_LABEL[l] || l}</option>)}
            </select>
          </label>
        ) : null}
        <label className="cc-text-meta font-mono text-gray-300">Kind{' '}
          <select value={kind} onChange={(e) => setKind(e.target.value)}
            className="cc-text-meta font-mono bg-black/40 border border-white/20 rounded px-1 py-1 text-gray-100">
            <option value="">All kinds</option>
            {KINDS.map((k) => <option key={k} value={k}>{kindLabel(k)}</option>)}
          </select>
        </label>
        <span className="cc-text-meta font-mono text-gray-400" data-testid="actions-sorted">sorted by priority</span>
      </div>
      <div role="tablist" aria-label="Action state" className="flex gap-1 border-b border-white/5">
        {TABS.map(([id, label]) => (
          <button key={id} role="tab" aria-selected={tab === id} onClick={() => setTab(id)}
            className={`px-3 py-2 cc-text-meta font-mono -mb-px border-b-2 ${tab === id ? 'border-cyan-400 text-cyan-300' : 'border-transparent text-gray-400 hover:text-white'}`}>
            {label} ({Number(counts[id]) || 0})
          </button>
        ))}
      </div>
      {error && !data ? <Unavailable error={error} /> : null}
      {!data && !error ? <div className="cc-text-meta font-mono text-cyan-400 animate-pulse">Loading…</div> : null}
      {data && !list.length ? <div className="cc-text-meta font-mono text-gray-400">Nothing here.</div> : null}
      {list.map((a) => <ActionCard key={a.id} action={a} days={daysOf(data)} onChanged={reload} />)}
      {escalated.length ? (
        <div className="space-y-2" data-testid="actions-escalated">
          <h3 className="text-sm font-bold text-white">Escalated to you <span className="font-normal cc-text-meta font-mono text-gray-300">(from {escalatedFrom(escalated)})</span></h3>
          {escalated.map((a) => <ActionCard key={a.id} action={a} days={daysOf(data)} onChanged={reload} />)}
        </div>
      ) : null}
      {below.length ? (
        <div className="p-2 rounded bg-black/30" data-testid="actions-below">
          <div className="cc-text-label font-mono uppercase tracking-wider text-gray-500">Below you (counts only)</div>
          <ul className="mt-1 flex flex-wrap gap-2">{below.map((r) => (
            <li key={r.level}>{levels.includes(r.level)
              ? <button type="button" onClick={() => setLevel(r.level)} title={`Show the list at ${r.label}`} className="px-2 py-0.5 rounded-full border border-white/20 cc-text-meta font-mono text-gray-200 hover:text-white">{belowPill(r)}</button>
              : <span className="px-2 py-0.5 rounded-full border border-white/20 cc-text-meta font-mono text-gray-200">{belowPill(r)}</span>}</li>
          ))}</ul>
        </div>
      ) : null}
    </section>
  )
}
