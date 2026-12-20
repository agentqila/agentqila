import React, { useEffect, useMemo, useState } from 'react'
import InfoTip from '../ds/InfoTip'
import WorkbenchInvestigation from '../WorkbenchInvestigation'
import FlightRecorder from './FlightRecorder'
import { Link, useSearchParams } from 'react-router-dom'
import { useStore } from '../../store'
import { capGroups, nextShown, LIST_CAP } from '../../ds/viewCap'
import TraceFlowGraph from '../TraceFlowGraph'
import RunToolGraph from './RunToolGraph'
import TraceTiming from '../TraceTiming'
import { timingOf, fmtMsFine, latencyTitle } from '../../traceTiming'
import { DetailPanel, StepTable } from '../../pages/ExecutionTrace'
import { contentView } from '../../ds/embeddedContent'
import { arr, num, fmtUsd, fmtCost, showingOf, fmtTokens, fmtSaved, fmtWhen, APPROX_REQUEST_NOTE, groupRequests, notesFor, runTabUrl, cleanUuid, cleanTurn, fetchJson, errText, childLabel } from '../../runsShared'

/* `handoffs` is the /api/runs/{id}/handoffs payload from RunPage (P13); its `notes` link requests across agents. */
function PipelineTrace({ runId, data, handoffs, handoffsError = null, onRetryHandoffs = null }) {
  const [params, setParams] = useSearchParams()
  const turn = cleanTurn(params.get('turn') || '')
  const agent = cleanUuid(params.get('agent') || '')
  const rawRequest = params.get('request') || ''
  const requestId = cleanUuid(rawRequest)  // lower-case, so notes and the list highlight match
  const debounced = useStore((s) => s.debouncedEventCount)
  const listKey = `${runId}|${turn}|${agent}`
  const [list, setList] = useState({ key: '', data: null, error: null })
  const [trace, setTrace] = useState({ id: '', data: null, error: null })
  const [openSeq, setOpenSeq] = useState(null)
  const [selected, setSelected] = useState(null)

  const agents = useMemo(() => [{ run_id: data.run.run_id, label: 'main' },
    ...arr(data.children).map((c) => ({ run_id: c.run_id, label: childLabel(c) }))], [data])
  const labelOf = (id) => (agents.find((a) => a.run_id === id) || {}).label || (id || '').slice(0, 8)
  const setParam = (k, v) => {
    const p = new URLSearchParams(params)
    p.set('tab', 'trace'); p.set('view', 'requests')
    if (v !== '' && v !== null && v !== undefined) p.set(k, String(v)); else p.delete(k)
    setParams(p)
  }

  // Request list: refetched on filter change and on live events (kept on screen while refreshing).
  useEffect(() => {
    let dead = false
    const q = new URLSearchParams()
    if (turn) q.set('turn', turn)
    if (agent) q.set('agent', agent)
    fetchJson(`/api/runs/${runId}/requests?${q}`)
      .then((d) => { if (!dead) setList({ key: listKey, data: d, error: null }) })
      .catch((e) => { if (!dead) setList((cur) => ({ key: listKey, data: cur.key === listKey ? cur.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, turn, agent, listKey, debounced])

  useEffect(() => {
    if (!requestId) return
    let dead = false
    setOpenSeq(null)
    fetchJson(`/api/trace/request/${encodeURIComponent(requestId)}`)
      .then((d) => { if (!dead) setTrace({ id: requestId, data: d, error: null }) })
      .catch((e) => { if (!dead) setTrace({ id: requestId, data: null, error: errText(e) }) })
    return () => { dead = true }
  }, [requestId])

  const cur = list.key === listKey ? list : { data: null, error: null }
  const listData = cur.data
  const tr = requestId && trace.id === requestId ? trace : { data: null, error: null }
  const t = tr.data
  const traceLoading = !!requestId && !tr.data && !tr.error
  const notes = arr(handoffs && handoffs.notes)
  const allGroups = useMemo(() => groupRequests(arr(listData && listData.requests), agents), [listData, agents])
  const [shownReqs, setShownReqs] = useState(LIST_CAP)  // render 100 requests, 'show more' adds 100
  const capped = useMemo(() => capGroups(allGroups, shownReqs), [allGroups, shownReqs])
  const groups = capped.groups
  const steps = useMemo(() => arr(t && t.steps), [t])
  const nodes = useMemo(() => arr(t && t.components).map((c) => ({ ...c, active: num(c.phase) <= 1 })), [t])
  const stepsBy = useMemo(() => {
    const m = {}
    for (const s of steps) (m[s.component] = m[s.component] || []).push(s)
    return m
  }, [steps])
  const { incoming, outgoing } = notesFor(requestId, notes)
  const timing = useMemo(() => timingOf(t), [t])
  const labels = useMemo(() => Object.fromEntries(nodes.map((n) => [n.id, n.label || n.id])), [nodes])

  return (
    <div className="grid grid-cols-1 lg:grid-cols-[320px_1fr] gap-4">
      <div className="glass-card p-3 max-h-[75vh] overflow-auto space-y-2">
        {num(data && data.run && data.run.total_compression_approx_requests) > 0
          ? <div className="cc-text-label font-mono text-gray-500">{APPROX_REQUEST_NOTE}</div> : null}
        <div className="flex items-center gap-2">
          <select value={agent} onChange={(e) => setParam('agent', e.target.value)} aria-label="Agent"
            className="flex-1 min-w-0 px-2 py-1 cc-text-label font-mono bg-white/5 border border-white/10 rounded text-gray-200">
            <option value="">All agents</option>
            {agents.map((a) => <option key={a.run_id} value={a.run_id}>{a.label}</option>)}
          </select>
          {turn ? <button onClick={() => setParam('turn', '')} className="cc-text-label font-mono text-cyan-300 whitespace-nowrap">turn {turn} ✕</button> : null}
        </div>
        {cur.error ? <div className="text-xs text-red-400 font-mono">{listData ? `Refresh failed: ${cur.error}` : cur.error}</div> : null}
        {!listData && !cur.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading requests…</div> : null}
        {listData && !groups.length ? <div className="text-xs text-gray-500 font-mono py-4 text-center">No requests recorded{turn || agent ? ' for this filter' : ''}.</div> : null}
        {groups.map((g) => (
          <div key={g.turn}>
            <button onClick={() => setParam('turn', g.turn)} className="cc-text-label uppercase tracking-wider text-gray-500 font-mono hover:text-white">
              {g.turn ? `Turn ${g.turn}` : 'Before the first turn'}
            </button>
            {g.agents.map((a) => (
              <div key={a.run_id} className="ml-2">
                <div className="cc-text-label text-gray-400 font-mono truncate" title={a.label}>{a.label}</div>
                {a.requests.map((r) => (
                  // Untraced requests (usage only) have no /api/trace/request record, so they don't open one.
                  <button key={r.request_id} disabled={!r.traced} onClick={() => setParam('request', r.request_id)}
                    title={r.traced ? '' : 'AgentQila recorded usage for this request but no trace'}
                    className={`block w-full text-left px-2 py-1 rounded cc-text-label font-mono ${r.request_id === requestId ? 'bg-cyan-500/10 text-cyan-300' : r.traced ? 'text-gray-400 hover:bg-white/5' : 'text-gray-600 cursor-default'}`}>
                    <div>{fmtWhen(r.created_at)} · {(r.model || '?').replace('claude-', '')} · {fmtUsd(r.cost_usd)}{r.latency_ms !== null && r.latency_ms !== undefined ? <span title={latencyTitle(r.latency_source)}> · {fmtMsFine(r.latency_ms)}</span> : null}{r.traced ? '' : ' (no trace)'}</div>
                    <div className="text-gray-600">
                      {fmtTokens(num(r.input_tokens) + num(r.cache_read_tokens) + num(r.cache_write_tokens))} in · hit {Math.round(num(r.cache_hit_rate) * 100)}%
                      {fmtSaved(r.compression_tokens_saved) ? <span className="text-emerald-400/80"> · {fmtSaved(r.compression_tokens_saved)}</span> : null}
                      {r.miss ? ' · cache miss' : ''}{r.warned ? ' · warned' : ''}{r.blocked ? ' · blocked' : ''}{r.error ? ' · error' : ''}
                    </div>
                  </button>
                ))}
              </div>
            ))}
          </div>
        ))}
        {capped.hidden > 0 ? (
          <button onClick={() => setShownReqs(nextShown)} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="show-more-requests">
            Show more ({capped.hidden} more requests)
          </button>
        ) : null}
        {listData && listData.totals ? (
          <div className="cc-text-label text-gray-500 font-mono" title="Every LLM call of this selection (lifetime), not just the ones listed">
            Total {fmtCost(listData.totals.cost_usd, listData.totals.approximate)} lifetime · {num(listData.totals.requests).toLocaleString('en-US')} LLM calls · {num(listData.totals.cache_misses)} cache misses{num(listData.totals.unpriced_requests) ? ` · ${num(listData.totals.unpriced_requests)} unpriced` : ''}
            {showingOf(listData.usage_rows, listData.usage_total) ? ` · list ${showingOf(listData.usage_rows, listData.usage_total)}` : ''}
          </div>
        ) : null}
        {listData && listData.truncated ? <div className="cc-text-label text-gray-600 font-mono">List truncated; filter by turn or agent.</div> : null}
      </div>
      <div className="space-y-4 min-w-0">
        {rawRequest && !requestId ? <div className="text-xs text-red-400 font-mono">invalid request id</div> : null}
        {!rawRequest ? <div className="glass-card p-3 cc-text-label text-gray-500 font-mono">Select a request to see what AgentQila did to it.</div> : null}
        {traceLoading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading request trace…</div> : null}
        {tr.error ? <div className="text-xs text-red-400 font-mono">{tr.error}</div> : null}
        {t ? (
          <div className="glass-card p-3 space-y-3">
            <div className="cc-text-label font-mono text-gray-400 flex flex-wrap gap-2">
              <Link to={runTabUrl(t.root_run_id || runId, 'overview')} className="text-cyan-300 hover:underline">Run</Link>
              <span>›</span>
              {t.turn_seq !== null && t.turn_seq !== undefined
                ? <button onClick={() => setParam('turn', t.turn_seq)} className="text-cyan-300 hover:underline">Turn {t.turn_seq}</button>
                : <span>Turn -</span>}
              <span>›</span>
              {t.run_id ? <button onClick={() => setParam('agent', t.run_id)} className="text-cyan-300 hover:underline">{labelOf(t.run_id)}</button> : <span>unknown agent</span>}
              <span>›</span>
              <span className="break-all">Request {t.request_id}</span>
            </div>
            {(() => {
              const cv = contentView(arr(listData && listData.requests).find((r) => r.request_id === requestId))
              if (!cv.show) return null
              return (
                <div className="cc-text-label font-mono space-y-1" data-testid="request-content">
                  <div className="text-gray-300">Content: {cv.label}</div>
                  <div className="text-gray-500">{cv.why}</div>
                  {cv.items.map((i) => (
                    <div key={i.seq} className="border border-white/10 rounded p-2">
                      <div className="text-gray-500">{i.role}{i.truncated ? ' (cut at 32 KB)' : ''}</div>
                      {i.text !== null ? <pre className="whitespace-pre-wrap break-words text-gray-200">{i.text}</pre> : null}
                    </div>
                  ))}
                </div>
              )
            })()}
            <button className="cc-text-body text-cyan-300 underline" onClick={() => setParam('context_compare', 'previous')}>Compare with previous turn</button>
            <details open={params.get('context_compare') === 'previous'}>
              <summary className="cc-text-body cursor-pointer text-cyan-300">Investigate this request's context</summary>
              <WorkbenchInvestigation key={t.request_id} initialB={t.request_id} autoPrevious={params.get('context_compare') === 'previous'} />
            </details>
            {incoming.map((n) => (
              <div key={'in' + n.writer_request_id + n.file} className="cc-text-label font-mono text-amber-200">
                Handoff: {n.text} · <button onClick={() => setParam('request', n.writer_request_id)} className="underline">open the writing request</button>
              </div>
            ))}
            {outgoing.map((n) => (
              <div key={'out' + n.reader_request_id + n.file} className="cc-text-label font-mono text-gray-400">
                Wrote {n.file}, later read by {labelOf(n.reader_run_id)} · <button onClick={() => setParam('request', n.reader_request_id)} className="underline">open the reading request</button>
              </div>
            ))}
            {handoffsError ? (
              <div className="cc-text-label font-mono text-gray-500">
                Handoff notes unavailable ({handoffsError}){onRetryHandoffs ? <> · <button onClick={onRetryHandoffs} className="underline">retry</button></> : null}
              </div>
            ) : null}
            {handoffs && handoffs.truncated ? (
              <div className="cc-text-label font-mono text-gray-500">Very large run: handoff notes may be incomplete.</div>
            ) : null}
            <div className="cc-text-label font-mono text-gray-400" data-testid="pipeline-caption">
              Pipeline <InfoTip label="About the pipeline">Pipeline for one request (as today). Each box shows what the stage did; tokens before to after are on the compression stages.</InfoTip>
              <div className="text-gray-500">Paths <InfoTip label="Request and reply path">Request path: Claude Code to Anthropic · Reply path: Anthropic back to Claude Code (the lower row, right to left).</InfoTip></div>
              <div className="text-gray-500">States <InfoTip label="State words">State words: applied, passed, warned, blocked, error, skipped.</InfoTip></div>
            </div>
            <TraceFlowGraph nodes={nodes} steps={steps} usage={t.usage} timing={timing} mode="request" selected={selected}
              onSelect={(id) => setSelected((c) => (c === id ? null : id))} />
            <div className="border-t border-white/5 pt-3">
              <TraceTiming timing={timing} timingSince={t.timing_since} steps={steps} labels={labels} />
            </div>
          </div>
        ) : null}
        {t ? <DetailPanel node={nodes.find((n) => n.id === selected) || null} steps={selected ? stepsBy[selected] || [] : []} mode="request" /> : null}
        {t ? <StepTable steps={steps} openSeq={openSeq} setOpenSeq={setOpenSeq} selected={selected} onSelect={setSelected} /> : null}
      </div>
    </div>
  )
}

/* Two views of one run: the request pipeline (what AgentQila did to each request) and the agents, tools and MCP graph. */
export default function RunTraceTab(props) {
  const [params, setParams] = useSearchParams()
  // The inner Agents and tools / Request pipeline / Flight recorder pane is ?pane= (an older ?view=graph|flight is still read); ?view= is the Requests / Spans switch.
  const paneParam = params.get('pane') || params.get('view')
  const view = ['graph', 'flight'].includes(paneParam) ? paneParam : 'pipeline'
  const setView = (v) => {
    const p = new URLSearchParams(params)
    p.set('tab', 'trace'); p.set('view', 'requests')
    if (v === 'graph' || v === 'flight') p.set('pane', v); else p.delete('pane')
    setParams(p)
  }
  const btn = (id, label) => (
    <button type="button" aria-pressed={view === id} onClick={() => setView(id)}
      className={`px-2.5 py-1 cc-text-label font-mono rounded ${view === id ? 'bg-white/10 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{label}</button>
  )
  return (
    <div className="space-y-3">
      <div className="flex gap-1" role="group" aria-label="trace view">{btn('graph', 'Agents and tools')}{btn('pipeline', 'Request pipeline (as today)')}{btn('flight', 'Flight recorder')}</div>
      {view === 'flight' ? <FlightRecorder runId={props.runId} /> : view === 'graph' ? <RunToolGraph key={props.runId} runId={props.runId} handoffs={props.handoffs} /> : <PipelineTrace {...props} />}
    </div>
  )
}

