import React, { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { fetchJson, runTabUrl } from '../../runsShared'
import InfoTip from '../ds/InfoTip'

export const FLIGHT_EMPTY = 'No flight-recorder metadata is available. Record a new run with the updated proxy, then retry.'
export default function FlightRecorder({ runId }) {
  const { ws } = useParams()
  const key = `${ws}|${runId}`
  const [revision, retry] = useState(0)
  const [state, setState] = useState({ key: '', status: 'loading' })
  useEffect(() => {
    let active = true
    setState({ key, status: 'loading' })
    fetchJson(`/api/runs/${encodeURIComponent(runId)}/flight-recorder`)
      .then(data => { if (active) setState({ key, status: 'ready', data }) })
      .catch(() => { if (active) setState({ key, status: 'error' }) })
    return () => { active = false }
  }, [key, revision, runId])
  const current = state.key === key ? state : { status: 'loading' }
  return <section className="glass-card p-4 space-y-4 cc-text-body" aria-label="Flight recorder" data-testid="flight-recorder">
    <h2 className="font-semibold flex items-center gap-2">Flight recorder <InfoTip label="About Flight recorder">Message structure, transformations, guard decisions, tool observations and usage. Content is not captured here. Events link by request and keyed tool identity.</InfoTip></h2>
    <button className="border rounded p-2" onClick={() => retry(r => r + 1)}>Refresh flight recorder</button>
    <div aria-live="polite">
      {current.status === 'loading' && <p>Loading flight-recorder metadata…</p>}
      {current.status === 'error' && <p>Could not read flight-recorder metadata. Check access and refresh.</p>}
      {current.status === 'ready' && !current.data?.requests?.length && <p>{FLIGHT_EMPTY}</p>}
      {current.status === 'ready' && current.data?.tool_chains?.map(chain => <details className="border rounded p-3" key={chain.tool_call_ref}>
        <summary>Linked tool {chain.tool_call_ref.slice(0, 12)} <InfoTip label="About linked tools">Proposal → guard policy → reported result. Missing phases remain unknown.</InfoTip></summary>
        <ul>{chain.observations.map((item, i) => <li key={`o${i}`}>{item.event.kind}: {item.event.evidence}; {item.event.outcome}; request {item.request_id}</li>)}
          {chain.policies.map((item, i) => <li key={`p${i}`}>Guard policy: {item.event.outcome}; revision {item.event.rule_digest?.slice(0, 12) || 'unavailable'}; request {item.request_id}</li>)}</ul>
      </details>)}
      {current.status === 'ready' && current.data?.requests?.map(request => <article className="border border-gray-700 rounded p-3 space-y-3" key={request.request_id}>
        <Link className="text-cyan-300 underline" to={runTabUrl(runId, 'trace', { request: request.request_id })}>Request {request.request_id}</Link>
        <p>Agent run: {request.run_id}</p>
        <p>Messages: {request.messages?.length ? request.messages.map(m => `${m.position + 1}: ${m.role} (${m.blocks} blocks)`).join(' · ') : 'Structure unavailable for this request.'}</p>
        {request.messages_truncated && <p>Message structure is incomplete.</p>}
        <details><summary>Transformation stages ({request.stages?.length || 0})</summary>
          <ul>{request.stages?.map((s, i) => <li key={i}>{s.component}: {s.action}; {s.tokens_before} → {s.tokens_after} estimated tokens; {s.duration_ms ?? 'unknown'} ms</li>)}</ul>
        </details>
        <details open><summary>Tool observations ({request.tools?.length || 0})</summary>
          <ul>{request.tools?.map((t, i) => <li key={i}>{t.kind}: {t.evidence}; {t.outcome}; link {t.tool_call_ref ? t.tool_call_ref.slice(0, 12) : 'unavailable'}</li>)}</ul>
          {!request.tools?.length && <p>No tool observations recorded for this request. Coverage may be incomplete.</p>}
        </details>
        <details open><summary>Guard policy decisions ({request.policies?.length || 0})</summary>
          <ul>{request.policies?.map((p, i) => <li key={i}>{p.trigger}: {p.outcome}; version {p.rule_version}; {p.history_available ? `exact revision ${p.rule_digest?.slice(0, 12)}` : 'historical revision unavailable'}; tool link {p.tool_call_ref?.slice(0, 12) || 'unavailable'}</li>)}</ul>
        </details>
        <p>Usage records: {request.usage?.length || 0}</p>
        <ul>{request.usage?.map((u, i) => <li key={i}>{u.estimated ? 'Estimated' : 'Provider-reported'}: {u.input_tokens} input, {u.output_tokens} output, {u.cache_read_tokens} cache-read tokens; latency {u.latency_ms ?? 'unknown'} ms</li>)}</ul>
      </article>)}
      {current.data?.truncated && <p>Timeline reached its record limit; coverage is incomplete.</p>}
      {current.data?.dropped > 0 && <p>{current.data.dropped} records lacked a usable request link.</p>}
    </div>
  </section>
}
