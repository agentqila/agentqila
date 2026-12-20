import React, { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import PageFrame from '../../components/ds/PageFrame'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useStore } from '../../store'
import NoData from '../../components/ds/NoData'
import Guide from '../../components/ds/Guide'
import useLoad from '../../components/ds/useLoad'
import DisabledAction from '../../components/run/DisabledAction'
import { fetchJson, fmtWhen } from '../../runsShared'
import IncidentStory from '../../components/run/IncidentStory'
import EntityLink from '../../components/ds/EntityLink'
import useAncestry from '../../components/ds/useAncestry'
import { useWsTo } from '../../components/ds/useHubBase'
import IncidentsBoard from '../../components/ds/IncidentsBoard'
import { INCIDENT_STATUSES, NO_RECORD_REASON, STATUS_LEGEND, headerFromRun, recommendedSteps, runParam, timelineFromGuard, touchedFromRun } from '../../ds/incidentView'

const CARD = 'glass-card p-4'
const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'
const DERIVED = (n) => `Derived from the run, not from an incident record${n}`

function Crumbs({ id }) {
  return (
    <div className="text-[11px] font-mono text-gray-500" data-testid="incident-crumbs">
      Monitoring &gt; <Link to="/incidents" className="hover:text-cyan-300">Incidents</Link>{id ? <> &gt; <span className="text-gray-300">{id}</span></> : null}
    </div>
  )
}

/* Incidents list (/incidents): there are no incident records, so it says so. A run can still be reviewed as an incident. */
function IncidentList() {
  const nav = useNavigate()
  const [text, setText] = useState('')
  const run = runParam(text.trim())
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Incidents</h1>} testid="incident-list">
      <div className="max-w-4xl space-y-4">
      <Crumbs />
      <IncidentsBoard />
      <section className={CARD}>
        <h2 className={H}>Review a run as an incident</h2>
        <div className="mt-1" data-testid="incident-none"><NoData id="incident-record" /></div>
        <p className="text-[11px] font-mono text-gray-500 mt-1">What this opens <InfoTip label="About the Incident layout">What this opens <InfoTip label="About the Incident layout">Opens the Incident layout with the parts that can be read from the run (guard firings, agents, tools). It is not saved.</InfoTip></InfoTip></p>
        <form className="mt-2 flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); if (run) nav(`/incidents/review?run=${run}`) }}>
          <input value={text} onChange={(e) => setText(e.target.value)} placeholder="run id (uuid)" aria-label="Run id" className="bg-white/5 border border-white/10 rounded px-2 py-1 text-xs font-mono text-gray-200 w-80" />
          <button type="submit" disabled={!run} className="px-3 py-1.5 rounded border border-cyan-500/30 bg-cyan-500/15 text-cyan-200 text-xs font-mono disabled:opacity-40">Open</button>
          {text && !run ? <span className="text-[10px] font-mono text-gray-500">Not a run id (expected a uuid like 0f7e9a3c-1111-4222-8333-444455556666).</span> : null}
        </form>
        <p className="text-[11px] font-mono text-gray-500 mt-3">Where to find a run id <InfoTip label="Where suspected runs come from">Where to find a run id <InfoTip label="Where suspected runs come from">Suspected runs come from the Anomalies list (owned by the Anomalies board, not duplicated here). Open a run from the Runs page and use its Warnings &amp; guard tab, then paste its id above.</InfoTip></InfoTip></p>
        <Guide answers="Which flagged runs need a person to look, and what happened in each." watch="Open incidents with no owner, or Contained ones that were never reviewed." action={{ label: 'Open Runs', to: '/runs' }} />
      </section>
      </div>
    </PageFrame>
  )
}

function TimelineRow({ e }) {
  return (
    <li className="py-1 text-xs font-mono flex flex-wrap items-center gap-x-3" data-testid="incident-event">
      <span className="text-gray-500 w-12">{e.t || '--:--'}</span>
      <span className="px-1.5 rounded border border-white/10 text-[10px] text-gray-200 w-16 text-center">{e.word}</span>
      <span className="text-gray-300">{e.text}</span>
    </li>
  )
}

function IncidentView({ id }) {
  const [params] = useSearchParams()
  const run = runParam(params.get('run') || '')
  const role = useStore((s) => (s.user ? s.user.role : ''))
  const ws = useWsTo()
  const [d] = useLoad(async () => {
    if (!run) return null
    const get = (p) => fetchJson(`/api/runs/${run}${p}`).catch((e) => ({ _error: e.message || 'unavailable' }))
    const [detail, guard, agents, tools] = await Promise.all([get(''), get('/guard'), get('/agents'), get('/tool-graph')])
    return { detail, guard, agents, tools }
  }, [run])
  const data = d.data
  const ok = (x) => (x && !x._error ? x : null)
  const guard = data ? ok(data.guard) : null
  const head = data ? headerFromRun(ok(data.detail), guard) : null
  const timeline = guard ? timelineFromGuard(guard) : []
  const touched = data ? touchedFromRun(ok(data.agents) ? data.agents.agents : [], ok(data.tools) ? data.tools.rows : []) : []
  const steps = recommendedSteps({ role, runId: run })
  const errs = data ? Object.entries(data).filter(([, v]) => v && v._error).map(([k, v]) => `${k}: ${v._error}`) : []
  const sNote = run && d.loading ? 'loading…' : ''
  const detail = data ? ok(data.detail) : null
  const ancestry = useAncestry(detail && detail.run)

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white" data-testid="incident-title">{id} {head && head.title ? `: ${head.title}` : ''}</h1>} testid="incident-page">
      <div className="max-w-5xl space-y-4">
      <div>
        <Crumbs id={id} />
        <div className="text-xs font-mono text-gray-400 mt-1 flex flex-wrap items-center gap-x-4 gap-y-1" data-testid="incident-facts">
          <span>Status: <NoData id="incident-status" compact /></span>
          <span>Owner: <NoData id="incident-owner" compact /></span>
          <span>Namespace: <NoData id="incident-namespace" compact /></span>
          <span>Severity: <NoData id="incident-severity" compact /></span>
          <span>Opened: {head && head.started ? <span title="Run start, not the time an incident was opened">{fmtWhen(head.started)} (run start)</span> : <NoData id="incident-opened" compact />}</span>
        </div>
        <div className="text-[11px] font-mono text-gray-500 mt-1">
          {run ? <>One page for a flagged run: <EntityLink bare kind="run" id={run} className="text-cyan-300 hover:underline"><>run {run.slice(0, 8)}</></EntityLink>{head ? `, ${head.client || 'unknown client'}${head.agent ? `, agent ${head.agent}` : ''}${head.stopped ? ', stopped' : ''}` : ''}. {sNote}</> : 'No run is attached. Open this page with ?run=<run id> to fill the parts that can be read from a run.'}
        </div>
        <div className="mt-2"><IncidentStory runId={run} data={detail} runs={ancestry} loading={d.loading} /></div>
        {errs.length ? <div className="text-[11px] font-mono text-amber-300 mt-1">Some run data could not be read: {errs.join('; ')}</div> : null}
      </div>

      <section className={CARD} data-testid="incident-status-section">
        <h2 className={H}>Status</h2>
        <div role="group" aria-label="Incident status" className="mt-2 flex flex-wrap items-center gap-1">
          {INCIDENT_STATUSES.map((s) => (
            <button key={s.id} type="button" aria-pressed="false" aria-disabled="true" title={`Not available: ${NO_RECORD_REASON}`}
              className="px-2 py-0.5 rounded border border-white/5 text-[11px] font-mono text-gray-600 cursor-not-allowed">{s.label}</button>
          ))}
          <span className="text-[10px] font-mono text-gray-500">Not available: {NO_RECORD_REASON}.</span>
        </div>
        <div className="text-[10px] font-mono text-gray-500 mt-1">{STATUS_LEGEND}</div>
      </section>

      <section className={CARD} data-testid="incident-happened">
        <h2 className={H}>What happened</h2>
        {timeline.length ? (
          <>
            <div className="text-[10px] font-mono text-gray-500">{DERIVED(': the newest guard firings of the run session (up to 20), oldest first.')}</div>
            <ul className="mt-1 divide-y divide-white/5">{timeline.map((e, i) => <TimelineRow key={i} e={e} />)}</ul>
          </>
        ) : null}
        <div className="mt-2"><NoData id="incident-timeline" /></div>
      </section>

      <section className={CARD} data-testid="incident-lineage">
        <h2 className={H}>Lineage excerpt</h2>
        <div className="mt-2"><NoData id="incident-lineage" /></div>
        <div className="text-[10px] font-mono text-gray-500 mt-1">The full data lineage view is on the <span>{run ? <EntityLink bare kind="run" id={run} tab="lineage" className="text-cyan-300 hover:underline"><span data-testid="incident-lineage-link">Lineage tab of this run</span></EntityLink> : <Link to={ws('/runs/lineage')} className="text-cyan-300 hover:underline" data-testid="incident-lineage-link">Lineage page</Link>}</span>.</div>
      </section>

      <section className={CARD} data-testid="incident-touched">
        <h2 className={H}>What the agent touched</h2>
        {touched.length ? (
          <>
            <div className="text-[10px] font-mono text-gray-500">{DERIVED(': agents, tools and MCP servers the run used.')}</div>
            <ul className="mt-1 divide-y divide-white/5">
              {touched.slice(0, 30).map((t, i) => (
                <li key={i} className="py-1 text-xs font-mono flex flex-wrap items-center gap-x-3">
                  <span className="text-gray-500 w-20">{t.kind}</span><span className="text-gray-200">{t.name}</span><span className="text-gray-500">{t.detail}</span>
                  {t.kind === 'Tool' || t.kind === 'MCP server' ? <span className="text-gray-500">grant: <NoData id="incident-grant-status" compact /></span> : null}
                </li>
              ))}
            </ul>
            {touched.length > 30 ? <div className="text-[10px] font-mono text-gray-500 mt-1">showing 30 of {touched.length}</div> : null}
          </>
        ) : null}
        <div className="mt-2"><NoData id="incident-data-classes" /></div>
      </section>

      <section className={CARD} data-testid="incident-blast">
        <h2 className={H}>Blast radius <span className="font-normal normal-case text-gray-500">· who else used the same tool or source</span></h2>
        <div className="mt-2"><NoData id="incident-blast" /></div>
      </section>

      <section className={CARD} data-testid="incident-steps">
        <h2 className={H}>Recommended next steps</h2>
        <ul className="mt-2 space-y-3">
          {steps.map((s) => (
            <li key={s.id} className="text-xs font-mono" data-testid={`incident-step-${s.id}`}>
              <div className="text-gray-200">{s.text}</div>
              <div className="text-[11px] text-gray-500">{s.why}{s.confirm ? ' Asks you to confirm first.' : ''}</div>
              <div className="mt-1">
                {!s.reason && s.to ? <Link to={s.to} className="inline-block px-3 py-1.5 rounded border border-cyan-500/30 bg-cyan-500/15 text-cyan-200 text-xs font-mono hover:bg-cyan-500/25">{s.label} →</Link>
                  : <DisabledAction label={s.label} tone={s.tone} reason={s.reason} testid={`incident-do-${s.id}`} />}
                {s.id === 'revoke' || s.id === 'rule' ? <span className="ml-2 text-[10px] text-gray-600">Needs manage privilege</span> : null}
              </div>
            </li>
          ))}
        </ul>
        <Guide answers="What to do next so the same thing cannot repeat, ordered by how much damage each step prevents." watch="A step you cannot take here (it says why); ask the privilege holder." action={{ label: 'Open Safety rules', to: '/guard' }} />
      </section>

      <section className={CARD} data-testid="incident-log">
        <h2 className={H}>Actions taken <span className="font-normal normal-case text-gray-500">· who and when</span></h2>
        <div className="mt-2"><NoData id="incident-actions-log" /></div>
      </section>
      </div>
    </PageFrame>
  )
}

export default function IncidentPage() {
  const { incidentId } = useParams()
  return incidentId ? <IncidentView id={incidentId} /> : <IncidentList />
}
