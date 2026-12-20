import React, { useMemo, useState } from 'react'
import { levelLabel, withLevelNames } from '../ds/levels'
import { Link, useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import { usePolling } from '../components/ds/usePolling'
import StatTile from '../components/ds/StatTile'
import InfoTip from '../components/ds/InfoTip'
import { HEURISTIC_NOTE, HALLUCINATION_NOTE } from '../ds/evalHonesty'
import Guide from '../components/ds/Guide'
import Alert from '../components/ds/Alert'
import ScopeBar from '../components/ds/ScopeBar'
import RunsBehind from '../components/ds/RunsBehind'
import ReasonNoData from '../components/ds/NoData'
import { TrendChart } from '../components/ds/Trend'
import { NoData, NoCell, Pill, Section, DisabledAction, Seg, TH, TD, useIsAdmin, MANAGE_REASON } from '../components/ds/Wf'
import { fetchJson } from '../runsShared'
import useTableFilter from '../components/ds/TableFilter'
import { seriesUrl, sparkValues, chartPoints, spanHours, fmtScore, fmtMs, fmtTokens } from '../ds/series'
import { withScope } from '../ds/scope'
import { ANALYTIC_VIEW, pageScope, scopedUrl, isCounted, scopeMiss, scopedWhat } from '../ds/scopeBehind'
import LoadNotes from '../components/ds/LoadNotes'
import LowScoringRuns from '../components/ds/LowScoringRuns'
import { runtimeModel, abDetail, datasetVariants, experimentList, runtimeFlow, basisShares, driftBanner, SHADOW_SHARES } from '../ds/evaluationView'
import PageFrame from '../components/ds/PageFrame'

const pill = (on) => `px-2.5 py-1 text-xs font-mono rounded ${on ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`
const th = TH
const td = 'py-1 pr-3'
const Err = ({ children }) => <div className="text-xs text-red-400 font-mono">{children}</div>
const signed = (d) => (d === null || d === undefined ? '—' : `${d > 0 ? '+' : d < 0 ? '−' : ''}${Math.abs(d).toFixed(3)}`)
const MODE_NOTE = {
  runtime: 'Scores sampled live traffic. Answers: is quality holding right now?',
  experiment: 'Compares variants before you trust a change. Answers: is B really better than A?',
}

function Runtime({ scope }) {
  const range = scope.range
  const counted = isCounted(scope)
  const key = scopedUrl('', scope)
  const where = counted ? 'for these runs' : 'in this range'
  // A run / runs / session reads its whole life (the server ignores the range); overall reads are unchanged.
  const [ev, reloadEvaluation] = useLoad(() => fetchJson(scopedUrl(`/api/evaluation?range=${range}`, scope)), [range, key], { swr: scopedUrl(`/api/evaluation?range=${range}`, scope) })
  // Drift alerts compare an agent with its own earlier baseline: recorded per agent over time, not per run, so they stay overall.
  const [al] = useLoad(() => (counted ? Promise.resolve(null) : fetchJson(`/api/quality-alerts?limit=20&range=${range}`)), [counted, range], { soft: null })
  const [tr, reloadTrend] = useLoad(() => fetchJson(scopedUrl(seriesUrl('evaluation', range), scope)), [range, key], { soft: null, swr: scopedUrl(seriesUrl('evaluation', range), scope) })
  usePolling(() => { reloadEvaluation(); reloadTrend() }, 30000, [range, key])
  const [ab] = useLoad(() => fetchJson('/api/ab-tests?limit=100'), [], { soft: [] })
  const m = useMemo(() => runtimeModel(ev.data, Array.isArray(al.data) ? al.data : undefined), [ev.data, al.data])
  const series = tr.data
  const fDrift = useTableFilter(m && m.drift, ['agent_id', a => (a.timestamp ? new Date(a.timestamp).toLocaleString() : '')], { noun: 'drift alert' })
  const fAgents = useTableFilter(m && m.agents, ['agent', 'basis', 'flag'], { noun: 'agent' })
  if (ev.error) return <Err>{counted ? scopeMiss(scope.kind, ev.error, 'evaluation') : `Could not load the evaluation: ${ev.error}`}</Err>
  if (!m) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading evaluation…</div>
  const hasDrift = m.driftAgents > 0
  const banner = driftBanner(m.drift)
  const shares = basisShares(ev.data && ev.data.kinds)
  const flow = runtimeFlow({ drifting: hasDrift, hasExperiments: Array.isArray(ab.data) && ab.data.length > 0 })
  return (
    <div className="space-y-4" data-testid="eval-runtime">
      <LoadNotes loads={[['quality alerts', al], ['evaluation trend', tr], ['A/B tests', ab]]} />
      <UpdatedAgo loads={[ev, tr]} />
      {banner ? (
        <Alert tone="warn" testid="eval-drift-banner" title={`Quality is drifting: ${banner.agent} fell from ${fmtScore(banner.from)} to ${fmtScore(banner.to)}`}
          action={<span className="flex gap-3 whitespace-nowrap"><Link to="/quality/results?mode=experiment" className="text-amber-200 underline hover:text-white">Test a fix</Link><Link to="/incidents/feed" className="text-amber-200 underline hover:text-white">See as anomaly</Link></span>}>
          Compared with its own baseline{banner.more ? `; ${banner.more} more agent${banner.more === 1 ? '' : 's'} drifting too` : ''}. Run an experiment to find the change that caused it.
        </Alert>) : null}
      {counted ? (
        <div className="text-[11px] font-mono text-gray-400" data-testid="eval-drift-scoped">
          <ReasonNoData reason="Drift alerts are not recorded per run: they compare an agent's recent average with its own earlier baseline over time, so they stay in the overall view." />
        </div>) : null}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <StatTile label="Average quality · estimate" testid="eval-avg" value={m.avg === null ? 'needs data' : `${(m.avg * 100).toFixed(1)} / 100`} tone={m.avg === null ? 'text-gray-400' : 'text-white'}
          sub={m.avg === null ? `no scored calls ${where}` : `mean of ${ev.data.scored.toLocaleString('en-US')} scored calls (word-overlap heuristics); refreshes every 30 seconds`} trend={{ values: sparkValues(series), higherIsBetter: true }}
          view={{ label: 'Open runs to inspect call scores', to: scopedUrl(`/runs?range=${range}`, scope) }}
          guide={{ answers: 'Is output quality holding up?', watch: 'a falling trend or a drift alert', healthy: m.avg !== null && !hasDrift, action: { label: 'Inspect run scores', to: scopedUrl(`/runs?range=${range}`, scope) } }} />
        <StatTile label="Scored" testid="eval-coverage" value={m.empty ? 'none' : ev.data.scored.toLocaleString('en-US')} sub={`${m.coverage} · ${m.unscored.toLocaleString('en-US')} calls not scored`}
          guide={{ answers: 'How much traffic is scored at all', watch: `${m.unscored.toLocaleString('en-US')} calls not scored`, healthy: !m.unscored, action: { label: 'See which calls are unscored', to: '/runs' } }}>
          <div className="mt-1"><NoCell id="eval.sampling" label="Sampling rate setting: not captured" /></div>
        </StatTile>
        <StatTile label="Judge spend (cost cap)" testid="eval-judge-spend" value="No data available" tone="text-gray-400" sub="no judge scoring is recorded"
          guide={{ answers: 'Is scoring affordable?', watch: 'above 90% of the cap', healthy: true }}>
          <div className="mt-1"><NoData id="eval.judge_spend" /></div>
        </StatTile>
        <StatTile label="How scores are made" testid="eval-basis" value={shares ? `${shares.checked}% checked` : 'Rules'} sub={m.kindsText}
          guide={{ answers: 'How exact is the average?', watch: 'judge share above 70%', healthy: !shares || shares.judge <= 70 }}>
          {shares ? <div className="text-[10px] font-mono text-gray-400 mt-1">Checked {shares.checked}% · judge {shares.judge}% <InfoTip label="What checked and judge mean"><b>Checked:</b> {shares.checked}% from fixed rules, exact. <b>Judge estimate:</b> {shares.judge}% from a model judge, approximate.</InfoTip></div> : null}
        </StatTile>
      </div>

      <div className="glass-card p-4">
        <h3 className="text-sm font-bold text-white mb-1">Average quality over time <span className="text-[10px] font-normal text-gray-500">(estimate)</span></h3>
        <TrendChart points={chartPoints(series)} range={range} spanHours={spanHours(series)} higherIsBetter />
      </div>

      {hasDrift ? (
        <div className="glass-card p-4" data-testid="eval-drift-list">
          <h3 className="text-sm font-bold text-white mb-2">Drift alerts</h3>
          {fDrift.bar}
          <table className="w-full text-xs font-mono"><thead className="text-gray-500"><tr><th className={th}>Agent</th><th className={th}>Recent</th><th className={th}>Baseline</th><th className={th}>Change</th><th className={th}>When</th><th className={th}>Runs behind it</th></tr></thead>
            <tbody>{fDrift.shown.map((a, i) => (
              <tr key={i} className="border-t border-white/5 text-gray-300"><td className={td}>{a.agent_id || '(no agent id)'}</td><td className={td}>{fmtScore(a.recent_avg)}</td><td className={td}>{fmtScore(a.baseline_avg)}</td>
                <td className={td}>{typeof a.delta_pct === 'number' ? `${a.delta_pct.toFixed(1)}%` : '—'} (drop)</td><td className={td}>{a.timestamp ? new Date(a.timestamp).toLocaleString() : '—'}</td><td className={td}><LowScoringRuns metric={a.source === 'eval' ? a.metric : ''} agent={a.agent_id || ''} /></td></tr>))}</tbody></table>
          <Guide answers="Which agents fell against their own baseline" watch="the same agent alerting again" action={{ label: 'Test a fix', to: '/quality/results?mode=experiment' }} />
        </div>
      ) : null}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="glass-card p-4" data-testid="eval-distribution">
          <h3 className="text-sm font-bold text-white mb-2">Score distribution {m.empty ? null : <span className="text-[10px] font-normal text-gray-500">{ev.data.scored.toLocaleString('en-US')} scored runs</span>}</h3>
          {m.empty ? <div className="text-xs text-gray-500 font-mono">needs data: nothing scored {where}</div> : (
            <div className="space-y-1.5">{m.distribution.map(d => (
              <div key={d.label} className="flex items-center gap-2 text-xs font-mono text-gray-300">
                <span className="w-16 text-gray-400">{d.label}</span>
                <div className="flex-1 h-2 bg-white/5 rounded" aria-hidden="true"><div className="h-2 rounded bg-cyan-400/70" style={{ width: `${d.share}%` }} /></div>
                <span className="w-32 text-right">{d.count.toLocaleString('en-US')} ({d.share}%) {d.word}</span>
              </div>))}</div>
          )}
          <Guide answers="How many answers are weak?" watch="below 0.5 above 5% of runs" healthy={m.empty || m.distribution[0].share + m.distribution[1].share < 10} action={{ label: 'Inspect run scores', to: scopedUrl(`/runs?range=${range}`, scope) }} />
        </div>
        <div className="glass-card p-4" data-testid="eval-agents">
          <h3 className="text-sm font-bold text-white mb-2">Score by agent</h3>
          {!m.agents.length ? <div className="text-xs text-gray-500 font-mono">needs data</div> : (
            <>{fAgents.bar}<table className="w-full text-xs font-mono"><thead className="text-gray-500"><tr><th className={th}>Agent</th><th className={th}>Score</th><th className={th}>Scored</th><th className={th}>Basis</th><th className={th}>vs average</th><th className={th}>vs 24 hours earlier</th></tr></thead>
              <tbody>{fAgents.shown.map(a => (
                <tr key={a.agent} className="border-t border-white/5 text-gray-300"><td className={td}>{a.agent}</td><td className={td}>{fmtScore(a.score)}</td><td className={td}>{a.scored}</td><td className={td}>{a.basis}</td><td className={td}>{a.flag}</td>
                  <td className={td}><NoCell id="eval.agent_prev" /></td></tr>))}</tbody></table></>
          )}
          <div className="mt-2 flex gap-3 items-center flex-wrap"><DisabledAction label="Pause the lowest agent" reason="Pausing is not available" planned /><NoCell id="eval.agent_pause" label="Pause: not available" /></div>
          <Guide answers="Which agent is dragging quality down?" watch="below 0.85 and falling" healthy={!m.agents.some(a => a.flag === 'below average')} action={{ label: 'Open Runs', to: '/runs' }} />
        </div>
      </div>

      {counted ? <RunsBehind scope={scope} metric="evaluation" testid="eval-runs-behind" title={`Runs behind these scores (${scopedWhat(scope.kind)})`} /> : null}

      <Section title="Scoring rules (runtime eval rules)" hint={<>Exact vs estimate <InfoTip label="Checked rules versus judge scores">Checked rules are exact. Judge scores are estimates.</InfoTip></>} testid="eval-rules"
        guide={{ answers: 'Which checks run on live traffic?', watch: 'critical checks that rely on a judge', allowed: false, denyReason: 'Edit via cc.config.json until config API lands', action: { label: 'Add a checked rule', to: '/quality/results' } }}>
        <div className="text-xs font-mono text-gray-300">Active scoring today: {m.kindsText}</div>
        <NoData id="eval.rules" />
      </Section>

      <Section title="Planning efficiency" hint={<>Inefficiency signals <InfoTip label="What planning efficiency means">Inefficiency signals, not plan correctness. They show wasted steps. A plan can be efficient and still wrong, or untidy and right.</InfoTip></>} testid="eval-planning">
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          {[['Re-plans per run', 'watch above 2.0', 'are agents re-planning too often?'], ['Loops per 100 runs', 'same step repeated 3+ times', 'are agents stuck repeating a step?'], ['Tool errors per step', 'watch above 5%', 'are tool calls failing?'], ['A new agent', 'needs 7 days of data', 'is the new agent efficient?']].map(([label, sub, q]) => (
            <StatTile key={label} label={label} value="No data available" tone="text-gray-400" sub={sub} guide={{ answers: q, watch: sub, healthy: true }} />))}
        </div>
        <NoData id="eval.plan" />
      </Section>

      <Section title="From a runtime problem to a rule" testid="eval-flow">
        <ol className="grid grid-cols-1 lg:grid-cols-4 gap-3">{flow.map(f => (
          <li key={f.n} className={`rounded-lg border p-3 text-xs font-mono ${f.state === 'Not available yet' ? 'border-dashed border-white/15' : 'border-white/10'}`}>
            <div className="text-white font-semibold">{f.n}. {f.title}</div><div className="text-gray-400 mt-1">{f.text}</div>
            <div className="mt-2"><Pill tone={f.capture ? 'plain' : f.state === 'Detected' ? 'warn' : 'info'}>{f.state}</Pill>{f.capture ? <div className="mt-1"><NoCell id={f.capture} label="Promote: not captured" /></div> : null}</div>
          </li>))}</ol>
      </Section>
      <div className="text-[10px] font-mono text-gray-600">About these scores <InfoTip label="Where the scores come from">Every score here is an AgentQila Behavior Evaluation (CBE) estimate from fixed rules. No LLM-judge score is recorded.</InfoTip> <InfoTip label="What these scores do not measure" testid="eval-honesty-tip">{HEURISTIC_NOTE} {HALLUCINATION_NOTE}</InfoTip> <Link to="/quality" className="text-cyan-300 hover:underline">Open the classic Quality page →</Link></div>
    </div>
  )
}

function VariantTable({ rows }) {
  const f = useTableFilter(rows, ['id', 'name'], { noun: 'variant' })
  return (
    <div className="space-y-2">{f.bar}<div className="overflow-x-auto"><table className="w-full text-xs font-mono min-w-[44rem]" data-testid="variant-table">
      <thead><tr><th className={th}>Variant</th><th className={th}>Score mean</th><th className={th}>Sample, 95% CI</th><th className={th}>Delta vs control</th><th className={th}>Cost / run</th><th className={th}>Latency P50 / P95 / P99</th></tr></thead>
      <tbody>{f.shown.map(r => (
        <tr key={r.id} className="border-t border-white/5 text-gray-300">
          <td className={td}>{r.id} · {r.name}</td><td className={td}>{fmtScore(r.mean)}</td>
          <td className={td}>{r.n}{r.ci === null || r.ci === undefined ? ' · range needs 2+ tests' : ` · ± ${r.ci.toFixed(3)}`}</td>
          <td className={td}>{r.control ? 'control' : signed(r.delta)}</td>
          <td className={td}>{r.tokens === null || r.tokens === undefined ? 'not recorded' : `${fmtTokens(r.tokens)} input tokens`} <NoCell id="eval.ab_cost" label="dollars: not captured" /></td>
          <td className={td}>{r.lat ? `${fmtMs(r.lat.p50)} / ${fmtMs(r.lat.p95)} / ${fmtMs(r.lat.p99)}` : 'not recorded'}</td>
        </tr>))}</tbody>
    </table></div></div>
  )
}

// Quality (up) against input tokens (left is cheaper): each marker is a variant, its 95% range a vertical bar.
function QualityCost({ rows }) {
  const pts = rows.filter(r => typeof r.mean === 'number' && typeof r.tokens === 'number')
  if (!pts.length) return <div className="text-xs text-gray-500 font-mono">No data available: needs at least one scored variant with recorded tokens.</div>
  const xs = pts.map(p => p.tokens); const lo = Math.min(...xs) * 0.7; const hi = Math.max(...xs) * 1.3 || 1
  const W = 420; const H = 180; const px = (v) => 40 + ((v - lo) / ((hi - lo) || 1)) * (W - 60); const py = (v) => 10 + (1 - Math.min(1, Math.max(0, v))) * (H - 40)
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full max-w-xl" role="img" aria-label="Quality against input tokens per run, one marker per variant" data-testid="quality-cost">
      <line x1="40" y1={H - 30} x2={W - 10} y2={H - 30} stroke="#334155" /><line x1="40" y1="10" x2="40" y2={H - 30} stroke="#334155" />
      {pts.map(p => (
        <g key={p.id}>
          {typeof p.ci === 'number' ? <line x1={px(p.tokens)} x2={px(p.tokens)} y1={py(p.mean + p.ci)} y2={py(p.mean - p.ci)} stroke="#67e8f9" strokeWidth="2" /> : null}
          <circle cx={px(p.tokens)} cy={py(p.mean)} r="5" fill="#22d3ee" /><text x={px(p.tokens) + 8} y={py(p.mean) + 4} fontSize="11" fill="#e5e7eb">{p.id}</text>
        </g>))}
      <text x="40" y={H - 8} fontSize="10" fill="#94a3b8">Input tokens per run (left is cheaper): {fmtTokens(lo)} to {fmtTokens(hi)}</text>
      <text x="4" y="14" fontSize="10" fill="#94a3b8">1.0</text><text x="4" y={H - 32} fontSize="10" fill="#94a3b8">0</text>
    </svg>
  )
}

function Shadow({ isAdmin }) {
  const [usage] = useLoad(() => fetchJson('/api/llm-usage?hours=720'), [], { soft: null })
  const models = (usage.data && Array.isArray(usage.data.models) ? usage.data.models : []).map(m => m.model).filter(Boolean)
  const [share, setShare] = useState(5)
  const [cand, setCand] = useState('')
  const why = isAdmin ? 'Shadow mode is not available' : MANAGE_REASON
  const cm = cand || models[0] || ''
  return (
    <Section title="Shadow mode" hint={<>Shadow traffic <InfoTip label="What shadow mode does">Copy some live traffic to a candidate model. Users only ever see the real answer.</InfoTip></>} testid="eval-shadow"
      guide={{ answers: 'How would a candidate model do on real traffic, without risk?', watch: 'shadow share above 10% (it doubles cost for that share)', allowed: false, denyReason: why, action: { label: 'Start shadow mode', to: '/quality/results' } }}>
      <Seg label="Share of traffic" value={share} onChange={setShare} options={SHADOW_SHARES.map(s => ({ id: s, label: `${s}%` }))} />
      {models.length
        ? <Seg label="Candidate" value={cm} onChange={setCand} options={models.map(x => ({ id: x, label: x.replace('claude-', '') }))} />
        : <div className="text-[11px] text-gray-500 font-mono">Candidate: no model has been called yet, so there is nothing to pick from.</div>}
      <div className="text-xs text-gray-300 font-mono">{share}% shadowed <InfoTip label="What the shadow share means">{share}% of live requests would also be sent to {cm ? cm.replace('claude-', '') : 'the candidate'}. Its answers are scored but never returned. Shadow adds the candidate cost on top of the real cost, so the sampled share costs about double.</InfoTip></div>
      <div className="flex gap-3 items-center flex-wrap">
        <DisabledAction label="Start shadow mode" reason={why} planned={isAdmin} />
        <DisabledAction label="Stop shadow" reason="Nothing is running" planned />
      </div>
      <div className="text-[11px] text-gray-500 font-mono">Start and replay <InfoTip label="What starting shadow mode asks, and how replay differs">On start you would be asked: Start copying {share}% of traffic? with the extra daily cost. Replay (on a Run or Turn) uses recorded requests; shadow mode uses live ones. Both need content to be stored, so neither works in Sealed mode.</InfoTip> <Link to="/runs" className="text-cyan-300 hover:underline">Replay with another model →</Link></div>
      <NoData id="eval.shadow" />
    </Section>
  )
}

function Experiment() {
  const isAdmin = useIsAdmin()
  const [ab] = useLoad(() => fetchJson('/api/ab-tests?limit=100'), [], { soft: [] })
  const [ds] = useLoad(() => fetchJson('/api/datasets'), [], { soft: [] })
  const dsList = Array.isArray(ds.data) ? ds.data : []
  const list = useMemo(() => experimentList(ab.data, dsList), [ab.data, ds.data]) // eslint-disable-line react-hooks/exhaustive-deps
  const fe = useTableFilter(list, ['id', 'name', 'source', 'status', 'winner', 'quality'], { noun: 'experiment' })
  const fd = useTableFilter(dsList, ['name', 'description'], { noun: 'dataset' })
  const [pick, setPick] = useState('')
  const sel = list.find(e => e.id === pick) || list[0] || null
  const dsSel = sel && sel.dsId ? dsList.find(d => d.id === sel.dsId) : null
  const [cmp] = useLoad(() => (dsSel ? fetchJson(`/api/datasets/${encodeURIComponent(dsSel.id)}/compare`) : Promise.resolve([])), [dsSel && dsSel.id], { soft: [] })
  const abd = useMemo(() => abDetail(ab.data), [ab.data])
  const runs = useMemo(() => datasetVariants(Array.isArray(cmp.data) ? cmp.data : [], dsSel ? dsSel.row_count : 0), [cmp.data, dsSel])
  const why = isAdmin ? 'Promoting, stopping or extending an experiment is not available' : MANAGE_REASON
  const rows = sel && sel.id === 'ab' ? abd.variants.map(v => ({ ...v })) : runs.map(r => ({ id: r.level, name: `Compression ${levelLabel(r.level)}`, mean: r.mean, n: r.n, ci: null, delta: r.delta, control: r.level === 'O0', tokens: r.inputTokens, lat: null }))
  const verdictText = sel && sel.id === 'ab' ? abd.verdict : runs.some(r => r.verdict === 'B better') ? withLevelNames('a level scores higher than O0') : runs.some(r => r.verdict === 'A better') ? withLevelNames('O0 scores higher than a level') : runs.length ? 'no difference' : 'not enough data'
  return (
    <div className="space-y-4" data-testid="eval-experiment">
      <Section title="A/B Tests (experiments)" hint={<>Experiments <InfoTip label="About experiments">Same A/B Tests and A/B Compare pages as today. Pending = draft.</InfoTip></>} testid="eval-experiments"
        guide={{ answers: 'What are we testing right now?', watch: 'running tests with too few calls', action: { label: 'New A/B Test', to: '/offline-eval/setups' } }}>
        {!list.length ? <div className="text-xs text-gray-500 font-mono">needs data: no A/B tests or datasets recorded yet</div> : (
          <div className="space-y-2">{fe.bar}<div className="overflow-x-auto"><table className="w-full text-xs font-mono min-w-[40rem]" data-testid="experiment-list">
            <thead><tr><th className={th}>ID</th><th className={th}>Name</th><th className={th}>Status</th><th className={th}>Calls</th><th className={th}>Quality A/B</th><th className={th}>Winner</th><th className={th} /></tr></thead>
            <tbody>{fe.shown.map(e => (
              <tr key={e.id} className={`border-t border-white/5 text-gray-300 ${sel && sel.id === e.id ? 'bg-cyan-500/5' : ''}`}>
                <td className={td}>{e.id}</td><td className={td}>{e.name}<div className="text-[10px] text-gray-600">{e.source}</div></td>
                <td className={td}><Pill tone="info" title="Pending, Running and Completed need an experiments record">{e.status}</Pill></td>
                <td className={td}>{e.calls.toLocaleString('en-US')}</td><td className={td}>{e.quality || '—'}</td><td className={td}>{e.winner || '—'}</td>
                <td className={td}><button type="button" aria-pressed={sel && sel.id === e.id} onClick={() => setPick(e.id)} className={pill(sel && sel.id === e.id)}>{sel && sel.id === e.id ? 'Open' : 'View'}</button></td>
              </tr>))}</tbody>
          </table></div></div>)}
        <NoCell id="eval.ab_status" label="Status Pending / Running / Completed and target calls: not captured" />
        <div className="text-[10px] font-mono"><Link to="/offline-eval/runs" className="text-cyan-300 hover:underline">Open A/B Compare →</Link> · <Link to="/offline-eval/setups" className="text-cyan-300 hover:underline">Open A/B Tests →</Link></div>
      </Section>

      {sel ? (
        <Section title={sel.name} testid="eval-experiment-detail" hint={`Compares: ${sel.id === 'ab' ? 'AgentQila on (A) and passthrough (B, control)' : withLevelNames('compression levels O0 to O3')} · On: ${sel.source === 'Dataset' ? `dataset ${sel.name}` : 'recorded proxy A/B tests'}`}
          right={<Pill tone="info">{sel.status}</Pill>}>
          <div className="rounded-lg border border-white/10 p-2 text-xs font-mono text-gray-200" data-testid="ab-verdict"><b>Verdict: {verdictText}</b> <span className="text-gray-400">{sel.id === 'ab' ? abd.why : <>Plain threshold, not a significance test. <InfoTip label="About the dataset verdict">Dataset runs record one mean per level; a range needs per-row scores. Read as a plain threshold, not a significance test.</InfoTip></>}</span></div>
          <Guide answers="Which variant is better, and is that reliable?" watch="confidence under 95% or fewer than 300 calls per variant" action={{ label: 'Extend sample', to: '/quality/results?mode=experiment' }} allowed={false} denyReason={why} />
          {rows.length ? <VariantTable rows={rows} /> : <div className="text-xs text-gray-500 font-mono">needs data: run this dataset at a level first</div>}
          <Guide answers="What does the better variant cost in money and time?" watch="cost up more than 10% or P95 up more than 0.5 s" healthy />
          <div className="text-sm font-bold text-white pt-1">Quality against cost</div>
          <QualityCost rows={rows} />
          <div className="text-[10px] text-gray-500 font-mono">How to read the chart <InfoTip label="How to read the chart">Each marker is a variant with its 95% range as a vertical bar. Up and to the left is better. Label letters name the variants. Cost is input tokens: dollars are not recorded.</InfoTip></div>
          <div className="flex gap-2 flex-wrap items-center" data-testid="eval-actions">
            <span className="text-xs text-gray-400 font-mono">Actions</span>
            <DisabledAction label="Promote variant" reason={why} planned={isAdmin} />
            <DisabledAction label="Stop experiment" reason={why} planned={isAdmin} danger />
            <DisabledAction label="Extend sample" reason={why} planned={isAdmin} />
            <DisabledAction label="Save as dataset" reason={why} planned={isAdmin} />
          </div>
          <div className="text-[10px] text-gray-600 font-mono">Promote and stop <InfoTip label="Why promote and stop may be disabled">Stop asks first: "Stop this experiment? Collected results stay, no more calls are made." Promote and Stop need the manage privilege on the namespace; without it the buttons are disabled with that reason.</InfoTip></div>
          <NoData id="eval.ab_actions" compact />
        </Section>) : null}

      <Shadow isAdmin={isAdmin} />

      <Section title="Datasets" hint={<>Datasets <InfoTip label="About datasets">Same Datasets page. Experiments can run on a dataset, replayed traffic or sampled live traffic.</InfoTip></>} testid="eval-datasets"
        guide={{ answers: 'What can we replay a test on?', watch: 'datasets older than 90 days', action: { label: 'Open Datasets', to: '/offline-eval/datasets' } }}>
        {!dsList.length ? <div className="text-xs text-gray-500 font-mono">needs data: no datasets yet</div> : <>{fd.bar}{fd.shown.map(d => (
          <div key={d.id} className="flex flex-wrap gap-x-4 border-t border-white/5 py-1.5 text-xs font-mono text-gray-300"><b className="text-white">{d.name}</b><span>{d.row_count} rows</span><span className="text-gray-500">{d.description || 'no description'}</span></div>))}</>}
      </Section>
    </div>
  )
}

export default function Evaluation() {
  const [sp, setSp] = useSearchParams()
  const mode = sp.get('mode') === 'experiment' ? 'experiment' : 'runtime'
  const [params] = useSearchParams()
  const scope = useMemo(() => pageScope(params, '24h'), [params])
  const setScope = sc => { const p = withScope(sp, sc); p.delete('window'); p.delete('mode'); setSp(p) }
  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white">Evaluation</h1>}
      about={<>Judging quality <InfoTip label="Two ways to judge quality">Two ways to judge quality: watch live traffic, or test a change before you trust it.</InfoTip></>}
      actions={
        <div className="flex gap-1" role="group" aria-label="Mode">
          <button onClick={() => { const p = new URLSearchParams(sp); p.delete('mode'); setSp(p) }} aria-pressed={mode === 'runtime'} className={pill(mode === 'runtime')}>Runtime (live traffic)</button>
          <button onClick={() => setSp({ mode: 'experiment' })} aria-pressed={mode === 'experiment'} className={pill(mode === 'experiment')}>Experiment (A/B test)</button>
        </div>
      }
    >
      <div className="text-[11px] text-gray-400 font-mono" data-testid="eval-mode-note">{mode === 'runtime' ? 'Runtime mode' : 'Experiment mode'} <InfoTip label="What this mode does">{MODE_NOTE[mode]}</InfoTip></div>
      {mode === 'runtime' ? (
        <ScopeBar scope={scope} setScope={setScope} view={ANALYTIC_VIEW} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
          note={isCounted(scope) ? 'Scores are the CBE results recorded for these runs; a subagent run is counted with its parent.' : 'This is an overall total: it adds up every run in the range. Pick a run or Session ID to see where the scores come from.'} />
      ) : (
        <div className="text-[11px] font-mono text-gray-500" data-testid="eval-experiment-overall">Overall <InfoTip label="Why experiments have no run or Session ID scope">Overall: experiments compare variants over A/B tests and datasets, which are not recorded per run or Session ID, so this mode has no run or Session ID scope.</InfoTip></div>
      )}
      {mode === 'runtime' ? <Runtime scope={scope} /> : <Experiment />}
    </PageFrame>
  )
}
