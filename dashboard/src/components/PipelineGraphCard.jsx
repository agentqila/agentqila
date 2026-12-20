import React, { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import TraceFlowGraph from './TraceFlowGraph'
import Guide from './ds/Guide'
import InfoTip from './ds/InfoTip'
import useLoad from './ds/useLoad'
import { panelModel, decisionBars, actionShares } from '../pipelineStats'
import { ACTION_COLOR } from './traceShared'
import { arr, num, fmtWhen, runTabUrl, fetchJson, errText } from '../runsShared'
import { PIPELINE_RANGES, DEFAULT_PIPELINE_RANGE, pipelineUrls, pipelineView, nounOf } from '../ds/pipelineScope'

const NO_STEPS = []

/* One pipeline component in the window: its counts (the same summary the graph box is made from), the breakdown
   by action, its top decisions, and the runs and requests where it acted or errored. */
import { ZOOM_MIN } from '../ds/graphZoom'
/* The pipeline overview opens at the toolbar minimum (40%) so the whole pipeline is in view; a zoom the viewer saved wins. */
export const PIPELINE_DEFAULT_ZOOM = ZOOM_MIN

export function FiredPanel({ component, fired, error }) {
  if (error) return <div className="cc-text-meta text-red-400 font-mono">{error}</div>
  if (!fired) return <div className="cc-text-meta text-cyan-400 font-mono animate-pulse">Finding where {component} acted…</div>
  const runs = arr(fired.runs)
  const reqs = arr(fired.requests)
  const m = panelModel(fired.summary)
  return (
    <div className="space-y-3 cc-text-meta font-mono">
      <div>
        <div className="text-gray-300" data-testid="stage-head">{component} · {m.head}</div>
        {m.box.enable && m.box.state === 'off' ? <div className="text-amber-300">To turn it on: {m.box.enable}</div> : null}
        <div className="mt-1">
          <div className="text-gray-500 mb-1">By action (requests)</div>
          {m.byAction.length ? (
            <>
              <div className="flex h-3 rounded-full overflow-hidden bg-white/10" role="img" aria-label={m.byAction.map((r) => `${r.action} ${r.requests}`).join(', ')}>
                {actionShares(m.byAction).map((r) => <div key={r.action} style={{ width: `${r.pct}%`, background: ACTION_COLOR[r.action] || '#374151' }} />)}
              </div>
              <div className="flex flex-wrap gap-x-4 text-gray-400 mt-1">
                {m.byAction.map((r) => <span key={r.action}><span style={{ color: ACTION_COLOR[r.action] || '#374151' }}>■</span> {r.action} {num(r.requests)}</span>)}
              </div>
            </>
          ) : <div className="text-gray-500">none in this window</div>}
        </div>
        {m.decisions.length ? (
          <div className="mt-3">
            <div className="text-gray-500 mb-1">Top decisions</div>
            <div className="space-y-2">
              {decisionBars(m.decisions).map((d, i) => (
                <div key={i} className="flex items-start gap-3" data-testid="decision-bar">
                  <span className="w-12 shrink-0 text-right text-gray-100">{d.requests} ×</span>
                  <div className="flex-1 min-w-0">
                    <div className="h-2 rounded-full bg-white/10"><div className="h-2 rounded-full" style={{ width: `${d.pct}%`, background: ACTION_COLOR[d.action] || '#374151' }} /></div>
                    <div className="text-gray-200 mt-1 break-words">{d.title}</div>
                    {d.sub ? <div className="cc-text-meta text-gray-500 break-words">{d.sub}</div> : null}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ) : null}
      </div>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <div>
          <div className="text-gray-500 mb-1">Runs where {component} acted or errored</div>
          {runs.map((r) => (
            <Link key={r.run_id} to={runTabUrl(r.run_id, 'trace')} className="block text-cyan-300 hover:underline truncate">
              {r.title || r.run_id} · {num(r.requests)} request(s)
            </Link>
          ))}
          {num(fired.unattributed) ? <div className="text-gray-500">{num(fired.unattributed)} request(s) without a run</div> : null}
          {!runs.length && !num(fired.unattributed) ? <div className="text-gray-500">It did not act or error in this window.</div> : null}
        </div>
        <div className="max-h-64 overflow-auto">
          <div className="text-gray-500 mb-1">Requests{fired.truncated ? ` (latest ${reqs.length} shown)` : ''}</div>
          {reqs.map((q) => (
            q.root_run_id
              ? <Link key={q.request_id} to={runTabUrl(q.root_run_id, 'trace', { request: q.request_id })} className="block text-gray-300 hover:text-cyan-300">{fmtWhen(q.created_at)} · {q.action} · turn {q.turn_seq ?? '-'}</Link>
              : <div key={q.request_id} className="text-gray-500">{fmtWhen(q.created_at)} · {q.action} · no run</div>
          ))}
        </div>
      </div>
    </div>
  )
}

/* The card of the Overview's "Pipeline across runs": the heading, how to read it, the reading guide, the graph and the
   click-through of the selected stage. The Overview (Classic and the widget panel) and the scoped pages all render this
   one component; `title` and `extra` (a range picker) are the only things a scoped page adds. */
export function PipelineGraphCard({ nodes, requests, selected, onSelect, fired, title = 'Pipeline across runs', extra = null, testid }) {
  const list = arr(nodes)
  return (
    <div className="glass-card p-3 space-y-3" data-testid={testid}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="cc-text-meta uppercase tracking-wider text-gray-500 font-mono">{title} · {num(requests)} requests · click a component to see where it acted</div>
        {extra}
      </div>
      <div className="cc-text-meta font-mono text-gray-500">How to read the graph <InfoTip label="How to read the pipeline graph">Request path from Claude Code through the pipeline to Anthropic, and the response path back, with how often each component ran and acted. Edge width = ran · glow = acted ÷ ran.</InfoTip></div>
      <Guide answers="Which pipeline stage acts or fails?" watch="a stage with errors" healthy={!list.some((n) => num(n.errors) > 0)} action={{ label: 'Open run Health', to: '/runs' }} />
      <TraceFlowGraph nodes={list} steps={NO_STEPS} mode="window" defaultZoom={PIPELINE_DEFAULT_ZOOM} total={requests} selected={selected}
        onSelect={(id) => onSelect(selected === id ? null : id)} />
      {selected ? <FiredPanel component={selected} fired={fired && fired.data} error={fired && fired.error} /> : null}
    </div>
  )
}

// A dropdown: the range is a fixed set (ds/pipelineScope PIPELINE_RANGES, the ids the server accepts).
export function RangePicker({ value, onChange, testid = 'pipeline-range' }) {
  return (
    <label className="cc-text-meta font-mono text-gray-400 flex items-center gap-2">Range
      <select value={value} onChange={(e) => onChange(e.target.value)} data-testid={testid}
        className="rounded border border-white/15 bg-transparent px-2 py-1 text-xs text-gray-200">
        {PIPELINE_RANGES.map(([id, label]) => <option key={id} value={id} className="text-black">{label}</option>)}
      </select>
    </label>
  )
}

const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s)

/* What stands in for the graph while it cannot be drawn: loading, a failed read (the reason and Retry) or an empty scope
   (the reason, never an empty graph). Null when the graph can be drawn. */
export function PipelineScopeStatus({ kind, error, loading, hasData, view, picker, retry, testid = 'scoped-pipeline' }) {
  const noun = nounOf(kind)
  const head = <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="text-sm font-bold text-white">Pipeline of this {noun}</h2>{picker}</div>
  const box = (body) => <section className="glass-card p-3 space-y-2" data-testid={testid} aria-label={`Pipeline of this ${noun}`}>{head}{body}</section>
  if (error && !hasData) {
    return box(
      <div role="alert" className="text-xs font-mono text-red-400" data-testid={`${testid}-error`}>
        Could not load the pipeline graph: {String(error)} <button type="button" className="underline text-cyan-300" onClick={retry} data-testid={`${testid}-retry`}>Retry</button>
      </div>)
  }
  if (loading && !hasData) return box(<div className="text-xs text-cyan-400 font-mono animate-pulse">Loading the pipeline graph…</div>)
  if (view.state === 'empty') return box(<div className="text-xs font-mono text-gray-400" data-testid={`${testid}-empty`}>{cap(view.reason)}.</div>)
  return null
}

/* The Overview's pipeline graph for one run, one session or one agent. `spec`: { base, params } (ds/pipelineScope.js);
   `kind`: 'run' | 'session' | 'agent'; `load(url)`: how the page reads (fetchJson by default; an application page passes
   its own request). A failed read says why and offers Retry; an empty scope says so (never an empty graph). */
export default function ScopedPipelineGraph({ spec, kind, load = fetchJson, testid = 'scoped-pipeline' }) {
  const [range, setRange] = useState(DEFAULT_PIPELINE_RANGE)
  const [selected, setSelected] = useState(null)
  const key = JSON.stringify([spec.base, spec.params])
  useEffect(() => { setSelected(null) }, [key, range])
  const [{ data, error, loading }, retry] = useLoad(() => load(pipelineUrls(spec, range).graph), [key, range])
  const [fired, setFired] = useState(null)
  const firedKey = selected ? `${selected}|${key}|${range}` : ''
  useEffect(() => {
    if (!selected) return undefined
    let dead = false
    load(pipelineUrls(spec, range, selected).fired)
      .then((x) => { if (!dead) setFired({ key: firedKey, data: x }) })
      .catch((e) => { if (!dead) setFired({ key: firedKey, error: errText(e) }) })
    return () => { dead = true }
  }, [firedKey]) // eslint-disable-line react-hooks/exhaustive-deps -- firedKey derives from selected, spec and range
  const view = useMemo(() => pipelineView(data, kind), [data, kind])
  const noun = nounOf(kind)
  const picker = <RangePicker value={range} onChange={setRange} testid={`${testid}-range`} />
  const status = PipelineScopeStatus({ kind, error, loading, hasData: !!data, view, picker, retry, testid })  // a plain call: null means the graph can be drawn
  if (status) return status
  const fire = fired && fired.key === firedKey ? fired : null
  return (
    <section aria-label={`Pipeline of this ${noun}`} className="space-y-1">
      <PipelineGraphCard testid={testid} title={`Pipeline of this ${noun}`} nodes={view.nodes} requests={view.requests} selected={selected}
        onSelect={setSelected} fired={fire} extra={picker} />
      {view.note ? <div className="cc-text-meta font-mono text-amber-300" data-testid={`${testid}-note`}>{view.note}</div> : null}
      {kind === 'agent' ? <div className="cc-text-meta font-mono text-gray-500">An agent graph counts every traced request of the runs the agent took part in; a run with several agents is counted whole.</div> : null}
    </section>
  )
}
