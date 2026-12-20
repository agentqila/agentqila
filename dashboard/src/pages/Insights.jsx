import React, { useMemo } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import ScopeBar from '../components/ds/ScopeBar'
import InfoTip from '../components/ds/InfoTip'
import RunsBehind from '../components/ds/RunsBehind'
import { withScope } from '../ds/scope'
import { ANALYTIC_VIEW, pageScope, scopedUrl, isCounted, scopeMiss, scopedWhat } from '../ds/scopeBehind'
import { NoData, NoCell, Pill, Section, DisabledAction, TH, TD } from '../components/ds/Wf'
import { fetchJson, fmtUsd } from '../runsShared'
import { modelRows, setupSteps, doneCount, reportSections } from '../ds/insightsView'
import SpendScopeNote from '../components/ds/SpendScopeNote'

const STATE_WORD = { done: ['Done', 'ok'], check: ['Check', 'warn'], todo: ['To do', 'plain'], unknown: ['Cannot tell', 'plain'] }

export default function Insights() {
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params, '7d'), [params])
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const counted = isCounted(scope)
  const key = params.toString()
  const since30 = useMemo(() => new Date(Date.now() - 30 * 864e5).toISOString(), [])
  const since7 = useMemo(() => new Date(Date.now() - 7 * 864e5).toISOString(), [])
  const [usageAll] = useLoad(() => fetchJson('/api/llm-usage?hours=168'), [], { soft: null, swr: '/api/llm-usage?hours=168' }) // the weekly report is an overall 7-day report
  // Model comparison: with a run / runs / session scope, those runs' own calls over their whole life (the window is ignored)
  const [usageScoped] = useLoad(() => (counted ? fetchJson(scopedUrl('/api/llm-usage?hours=168', scope)).catch(e => ({ error: String(e && e.message || e) })) : Promise.resolve(null)), [key])
  const usage = counted ? { data: usageScoped.data && !usageScoped.data.error ? usageScoped.data : null, loading: usageScoped.loading } : usageAll
  const scopedError = counted && usageScoped.data && usageScoped.data.error ? usageScoped.data.error : ''
  const [proxy] = useLoad(() => fetchJson('/api/guard/restart'), [], { soft: null })
  const [runs] = useLoad(() => fetchJson(`/api/runs?since=${encodeURIComponent(since30)}&limit=5`), [since30], { soft: null })
  const [chans] = useLoad(() => fetchJson('/api/rules/channels'), [], { soft: null })
  const [storage] = useLoad(() => fetchJson('/api/content-storage'), [], { soft: null })
  const [ov] = useLoad(() => fetchJson(`/api/overview?since=${encodeURIComponent(since7)}`), [since7], { soft: null, swr: '/api/overview?window=7d' })
  const [ev] = useLoad(() => fetchJson('/api/evaluation?range=7d'), [], { soft: null, swr: '/api/evaluation?range=7d' })
  const [gs] = useLoad(() => fetchJson('/api/guard/summary?days=7'), [], { soft: null })
  const models = useMemo(() => modelRows(usage.data), [usage.data])
  const steps = useMemo(() => setupSteps({ proxy: proxy.data, runs: runs.data, channels: chans.data, storage: storage.data }), [proxy.data, runs.data, chans.data, storage.data])
  const report = useMemo(() => reportSections({ usage: usageAll.data, overview: ov.data, evaluation: ev.data, guard: gs.data }), [usageAll.data, ov.data, ev.data, gs.data])
  const next = steps.find(s => s.state === 'todo' || s.state === 'check')
  return (
    <div className="space-y-4" data-testid="insights-page">
      <PageFrame title="Insights" heading={<h1 className="text-lg font-bold text-white">Insights</h1>} about={<>Three small helpers <InfoTip label="What this page does">Three small helpers: compare models, finish setup, and a plain-language weekly report.</InfoTip></>} />
      <UpdatedAgo loads={[usageAll, ov, ev]} />
      <SpendScopeNote />
      <ScopeBar scope={scope} setScope={setScope} view={ANALYTIC_VIEW} rangeNote="The model comparison always covers the last 7 days; the setup checklist and the weekly report are overall."
        sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        note={counted ? 'Only the model comparison narrows to these runs. The setup checklist and the weekly report describe the whole installation and stay overall.' : 'This is an overall total: it adds up every run in the last 7 days. Pick a run or Session ID to compare the models it used.'} />

      <Section title={counted ? `Model comparison · ${scopedWhat(scope.kind)}, whole life` : 'Model and provider comparison · last 7 days'} testid="insights-models"
        guide={{ answers: 'Is a cheaper or faster model good enough for some work?', watch: 'a switch candidate with quality within 0.02', action: { label: 'Test a fix', to: '/quality/results?mode=experiment' } }}>
        {usage.loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading models…</div> : scopedError ? <div className="text-xs text-red-400 font-mono" data-testid="insights-scope-error">{scopeMiss(scope.kind, scopedError, 'model comparison')}</div> : !models.length ? <div className="text-xs text-gray-500 font-mono">{counted ? 'No model calls recorded for these runs.' : 'No model calls recorded in the last 7 days.'}</div> : (
          <div className="overflow-x-auto"><table className="w-full text-xs font-mono min-w-[40rem]">
            <thead><tr><th className={TH}>Model</th><th className={TH}>Cost / request</th><th className={TH}>Latency P50 / P95 / P99</th><th className={TH}>Quality</th><th className={TH}>Requests</th><th className={TH}>Suggestion</th></tr></thead>
            <tbody>{models.map(m => (
              <tr key={m.model} className="border-t border-white/5 text-gray-300">
                <td className={TD}>{m.model}</td>
                <td className={TD}>{m.costPerRequest === null ? (m.priced ? 'n/a' : 'unpriced model') : `${m.approximate ? '≈' : ''}${m.costPerRequest < 0.01 ? '<$0.01' : fmtUsd(m.costPerRequest)}`}</td>
                <td className={TD}><NoCell id="ins.model_latency" /></td>
                <td className={TD}><NoCell id="ins.model_quality" /></td>
                <td className={TD}>{m.requests.toLocaleString('en-US')}</td>
                <td className={TD}><NoCell id="ins.suggestion" /></td>
              </tr>))}</tbody>
          </table></div>)}
        <NoData id="ins.model_latency" compact />
        <NoData id="ins.model_quality" compact />
        <div className="text-[10px] text-gray-600 font-mono">Cost per request <InfoTip label="How cost per request is worked out">Cost per request is the priced spend of the model divided by its requests. Provider comparison needs the provider on each request (see Reliability).</InfoTip></div>
      </Section>

      {counted ? <RunsBehind scope={scope} metric="usage" testid="insights-runs-behind" title={`Runs behind these models (${scopedWhat(scope.kind)})`} /> : null}

      <Section title={`Setup checklist · ${doneCount(steps)} of ${steps.length} done`} testid="insights-setup"
        guide={{ answers: 'Is everything connected and healthy?', watch: 'any step not done, or an integration unhealthy', healthy: !next, action: next && next.act ? { label: `Fix the next step: ${next.text}`, to: next.act.to } : null }}>
        <ol className="space-y-1.5">{steps.map((s, i) => {
          const [word, tone] = STATE_WORD[s.state]
          return (
            <li key={s.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-white/5 pt-1.5 text-xs font-mono text-gray-300" data-testid={`setup-${s.id}`}>
              <span className="w-5 text-gray-500">{i + 1}.</span><Pill tone={tone}>{word}</Pill>
              <span className="text-white">{s.text}</span><span className="text-gray-500 flex-1 min-w-[12rem]">{s.sub}</span>
              {s.state !== 'done' && s.act ? <Link to={s.act.to} className="text-cyan-300 hover:underline">{s.act.label} →</Link> : s.state === 'done' ? <span className="text-gray-600">No action needed</span> : null}
              {s.capture ? <NoCell id={s.capture} label="health not captured" /> : null}
            </li>)
        })}</ol>
        <NoData id="ins.setup_integrations" compact />
        <div className="text-[10px] text-gray-600 font-mono" data-testid="insights-setup-overall">Overall <InfoTip label="Why the checklist is not scoped">Overall: the checklist describes this installation (proxy, rules, storage), not a run or Session ID.</InfoTip></div>
      </Section>

      <Section title="Weekly report preview" testid="insights-weekly" hint={<>Weekly <InfoTip label="When the report is sent">Sent Mondays to the Info routes, in plain language</InfoTip></>}
        guide={{ answers: 'What would a non-technical reader learn this week?', watch: 'a sentence that needs a decision', allowed: false, denyReason: 'No weekly report job exists yet', action: { label: 'Send me a test copy', to: '/guard/alerts' } }}>
        <div className="rounded-lg border border-white/10 p-3 space-y-1.5 text-sm text-gray-200">
          <div className="font-semibold text-white">Your AI agents, last 7 days</div>
          {report.map(r => (
            <div key={r.head} className="text-xs font-mono"><b className="text-gray-100">{r.head}</b>{' '}
              {r.text ? <span className="text-gray-300">{r.text}</span> : r.capture ? <NoCell id={r.capture} label="No data available: no approvals backend connected" /> : <span className="text-gray-500">No data available for this section.</span>}</div>))}
        </div>
        <div className="flex gap-3 items-center flex-wrap">
          <DisabledAction label="Send me a test copy" reason="Weekly reports are not available" planned />
          <NoCell id="ins.weekly" label="Schedule and delivery: not captured" />
        </div>
        <div className="text-[10px] text-gray-600 font-mono" data-testid="insights-weekly-overall">Overall total <InfoTip label="Why the report is not scoped">Overall total: the report always adds up every run of the last 7 days; it is not recorded per run or Session ID.</InfoTip></div>
        <div className="text-[10px] text-gray-600 font-mono">Where figures come from <InfoTip label="Where the figures come from">Figures come from the same endpoints as the other pages. Quality is a rule-based estimate.</InfoTip></div>
      </Section>
    </div>
  )
}
