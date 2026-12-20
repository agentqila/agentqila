import React, { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import StatTile from '../components/ds/StatTile'
import InfoTip from '../components/ds/InfoTip'
import Guide from '../components/ds/Guide'
import ScopeBar from '../components/ds/ScopeBar'
import { TrendChart } from '../components/ds/Trend'
import { parseScope, withScope, overallScope, scopeParams, scopeUrl, sessionScope, rangeHours, supports } from '../ds/scope'
import LoadNotes from '../components/ds/LoadNotes'
import { sessionLabel, shortId } from '../ds/scopeSearch'
import { fetchJson } from '../runsShared'
import { sharedJson, hourAlignedSince } from '../ds/sharedRead'
import { readContextKey } from '../api'
import { seriesUrl, sparkValues, chartPoints, spanHours, fmtTokens, fmtMoney } from '../ds/series'
import { fmtWhen } from '../runsShared'
import { NoData, NoCell, Section, DisabledAction, Seg, useIsAdmin, MANAGE_REASON } from '../components/ds/Wf'
import ReasonNoData from '../components/ds/NoData'
import CapabilityGate from '../components/ds/CapabilityGate'
import { reachRows, reachSummary, stepRows, fmtBytes } from '../ds/reachView'
import { shadowRows, shadowState, fmtCount, fmtUsd, bucketText } from '../ds/shadowView'
import { stageRows, totals, agentRows, pageGuide, eligibleRows, dictionaryTop, QUALITY_BANDS, scopedView, runsCapNote, scopeMissText } from '../ds/compressionView'
import StoryTip from '../components/ds/StoryTip'
import Collapsible from '../components/ds/Collapsible'
import { savingsStory } from '../ds/tabStories'
import PageFrame from '../components/ds/PageFrame'

const th = 'text-left font-normal py-1 pr-3'
const td = 'py-1 pr-3'

const COUNTED = ['run', 'runs', 'session']

export function StageTable({ rows, g, manageWhy, empty }) {
  return (
    <div className="glass-card p-4" data-testid="comp-stage-table">
      <h3 className="text-sm font-bold text-white mb-2">By stage</h3>
      {!rows.length ? <div className="text-xs text-gray-500 font-mono">{empty}</div> : (
        <table className="w-full text-xs font-mono">
          <thead className="text-gray-500"><tr><th className={th}>Stage</th><th className={th}>Status</th><th className={th}>Ran</th><th className={th}>Acted</th><th className={th}>Tokens saved</th><th className={th}>Share</th><th className={th}>$ saved (est.)</th><th className={th}>Next</th></tr></thead>
          <tbody>{rows.map(r => (
            <tr key={r.id} className="border-t border-white/5 text-gray-300">
              <td className={td}>{r.label}</td><td className={td}>{r.stateText}</td><td className={td}>{r.ran.toLocaleString('en-US')}</td><td className={td}>{r.acted.toLocaleString('en-US')}</td>
              <td className={td}>{r.idle ? '—' : fmtTokens(r.tokens)}</td><td className={td}>{r.idle ? '—' : `${r.share}%`}</td><td className={td}>{r.idle ? '—' : fmtMoney(r.usd)}</td>
              <td className={td}>{r.action ? <Link to={r.action.to} title={r.action.hint || manageWhy} className="text-cyan-300 hover:underline">{r.action.label} →</Link> : <span className="text-gray-500">No action needed</span>}</td>
            </tr>))}</tbody>
        </table>
      )}
      <Guide answers="Which stage saved what, and which sat idle" watch={g.watch} healthy={g.healthy} action={g.action} />
    </div>
  )
}

/* "What compression could touch": a window's request bytes by part, from GET /api/compression/scope. The core adds
   them up; the page only shows them. Estimated tokens (4 bytes per token), numbers only. */
export function ReachSection({ reach }) {
  const d = reach.data
  const rows = useMemo(() => reachRows(d), [d])
  const sum = useMemo(() => reachSummary(d), [d])
  const steps = useMemo(() => stepRows(d), [d])
  return (
    <Section title="What compression could touch" testid="comp-reach"
      hint={<>Request bytes by part <InfoTip label="What could be touched">The size of each request split into what AgentQila can act on (system prompt, messages, tool results) and what it never sees (tool schemas, tool call arguments, images, structure). Tokens are estimated at 4 bytes each.</InfoTip></>}
      guide={{ answers: 'How much of what we send can compression even reach?', watch: 'a large share in tool schemas or images', healthy: !sum || sum.share >= 50 }}>
      {!sum ? <div className="text-xs text-gray-500 font-mono" data-testid="comp-reach-empty">needs data: no request in this range recorded its parts yet</div> : (
        <>
          <div className="text-xs font-mono text-gray-300" data-testid="comp-reach-summary">
            {sum.share}% of the bytes ({fmtBytes(sum.touchableBytes)} of {fmtBytes(sum.touchableBytes + sum.untouchableBytes)}) are compiler scope; {fmtBytes(sum.untouchableBytes)} are never seen. Inside the scope, {sum.savedInScope}% was removed over {sum.coverage || `${sum.requests.toLocaleString('en-US')} requests`}{sum.truncated ? ' (the newest 20,000)' : ''}.
          </div>
          <table className="w-full text-xs font-mono">
            <thead className="text-gray-500"><tr><th className={th}>Part</th><th className={th}>Scope</th><th className={th}>Before</th><th className={th}>After</th><th className={th}>Share</th><th className={th} /></tr></thead>
            <tbody>{rows.map(r => (
              <tr key={r.id} className="border-t border-white/5 text-gray-300">
                <td className={td} title={r.hint}>{r.label}</td><td className={td}>{r.touchable ? 'compiler' : 'never seen'}</td>
                <td className={td}>{fmtBytes(r.before)}</td><td className={td}>{fmtBytes(r.after)}</td><td className={td}>{r.share}%</td>
                <td className={`${td} w-32`}><div className="h-2 bg-white/5 rounded" aria-hidden="true"><div className={`h-2 rounded ${r.touchable ? 'bg-emerald-400/70' : 'bg-gray-500/70'}`} style={{ width: `${r.bar}%` }} /></div></td>
              </tr>))}</tbody>
          </table>
          {steps.length ? (
            <div className="text-[11px] font-mono text-gray-400" data-testid="comp-reach-steps">
              {steps.map(s => `${s.name}: acted on ${s.applied} of ${s.requests}${s.skipped ? `, skipped ${s.skipped}` : ''}, ${s.saved.toLocaleString('en-US')} tokens saved`).join(' · ')}
            </div>
          ) : null}
        </>
      )}
    </Section>
  )
}

/* "What compression would save": the shadow recorder's counts per content kind and technique, from GET /api/compression/shadow.
   Nothing here changed a request: the recorder computes what each technique WOULD have saved on live traffic. The
   recall column counts how many of the question's words survive a selection; it is not a quality measurement. */
export function ShadowSection({ shadow }) {
  const d = shadow.data
  const st = useMemo(() => shadowState(d), [d])
  const rows = useMemo(() => shadowRows(d), [d])
  return (
    <Section title="What compression would save" testid="comp-shadow"
      hint={<>Counted on live traffic, nothing was changed <InfoTip label="What would save means">For each tool result or large text block, the recorder works out what a technique would have removed, without touching the request. It looks at what the proxy forwards, after the proxy's own compression, so a technique the proxy already applies shows only the saving that remains. Bytes and tokens are estimates (4 bytes per token). The cost columns weigh the saving by the prompt cache: cold means the whole prefix was being rewritten anyway, so the saving is worth the full price; warm means the cached prefix was still valid, so a cut inside it would force a rewrite, which can cost more than it saves. The recall column is a proxy: of the question's distinctive words that appear in the block, the share still present after BM25 selection. It does not measure answer quality. The Evidence column links the cell to the synthetic-task matrix (one model).</InfoTip></>}
      guide={{ answers: 'Where do the compression matrix findings apply to our real traffic?', watch: 'a technique that saves a lot where the matrix says it lost answers', healthy: true }}>
      {!d ? null : st.kind === 'off' || st.kind === 'collecting' ? (
        <div className="text-xs text-gray-500 font-mono" data-testid={`comp-shadow-${st.kind}`}>{st.text}</div>
      ) : null}
      {d && st.kind === 'ready' ? <div className="text-xs font-mono text-gray-300" data-testid="comp-shadow-summary">{st.text}</div> : null}
      {rows.length ? (
        <div className="overflow-x-auto">
          <table className="w-full text-[11px] font-mono" data-testid="comp-shadow-table">
            <thead><tr className="text-left text-gray-500">
              <th className="pr-2 font-normal">Content</th><th className="pr-2 font-normal">Technique</th><th className="pr-2 font-normal text-right">Blocks</th>
              <th className="pr-2 font-normal text-right">Would save</th><th className="pr-2 font-normal text-right">Tokens</th>
              <th className="pr-2 font-normal text-right">Cost, cache cold</th><th className="pr-2 font-normal text-right">Cost, cache warm</th>
              <th className="pr-2 font-normal text-right">Question words kept</th><th className="font-normal">Evidence</th>
            </tr></thead>
            <tbody>
              {rows.map(r => (
                <tr key={r.key} className={`border-t border-white/5 ${r.enough ? 'text-gray-300' : 'text-gray-500'}`} data-testid="comp-shadow-row" data-enough={r.enough ? '1' : '0'}>
                  <td className="pr-2 py-1">{r.kind}</td>
                  <td className="pr-2">{r.technique}</td>
                  <td className="pr-2 text-right">{fmtCount(r.blocks)}{r.enough ? '' : <span className="text-amber-300/80" title="Fewer blocks than needed for the figures to mean much"> not enough data</span>}</td>
                  <td className="pr-2 text-right">{r.savePct == null ? '-' : `${r.savePct}%`} <span className="text-gray-500">of {fmtBytes(r.bytes)}</span></td>
                  <td className="pr-2 text-right">{fmtCount(r.tokensSaved)}</td>
                  <td className="pr-2 text-right">{fmtUsd(r.usdCold)}</td>
                  <td className="pr-2 text-right" title={r.rewrite ? `${fmtCount(r.rewrite)} cached tokens would be rewritten` : undefined}>{fmtUsd(r.usdWarm)}</td>
                  <td className="pr-2 text-right" title={r.hasRecall ? `Blocks per tenth of recall, 0-10% up to 90-100%: ${bucketText(r.buckets)}` : undefined}>
                    {r.hasRecall ? <>{Math.round(r.recallMean * 100)}% kept · {r.lt80Pct}% of blocks below 80%</> : <span className="text-gray-600">n/a</span>}
                  </td>
                  <td className={r.evidence.known ? '' : 'text-gray-500'} title={r.evidence.detail}>{r.evidence.text}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {d ? <div className="text-[10px] font-mono text-gray-600">Quality of the kept text: <NoCell id="comp.shadow-quality" label="not measured here" /> · Which request a figure came from: <NoCell id="comp.shadow-drilldown" label="not recorded" /></div> : null}
    </Section>
  )
}

function AgentBars({ agents, empty, title, extra }) {
  return (
    <div className="space-y-1.5">{!agents.length ? <div className="text-xs text-gray-500 font-mono">{empty}</div> : agents.map(a => (
      <div key={a.agent} className="flex items-center gap-2 text-xs font-mono text-gray-300">
        <span className="w-40 truncate" title={a.agent}>{a.agent}</span>
        <div className="flex-1 h-2 bg-white/5 rounded" aria-hidden="true"><div className="h-2 rounded bg-emerald-400/70" style={{ width: `${a.bar}%` }} /></div>
        <span className="w-44 text-right">{fmtTokens(a.tokens)} tok · {fmtMoney(a.usd)} · {a.requests} req</span>
      </div>))}</div>
  )
}

/* One run, a few runs or one session: the figures are summed by the server from the runs' recorded rows
   (GET /api/compression-scope), over the runs' whole life. The list of runs behind them is the trace back. */
function ScopedCompression({ scope, setScope, manageWhy }) {
  const qs = scopeParams(scope).toString()
  const [sc] = useLoad(() => fetchJson(`/api/compression-scope?${qs}`), [qs])
  const v = useMemo(() => scopedView(sc.data), [sc.data])
  const g = pageGuide(v.rows)
  const d = sc.data
  const what = scope.kind === 'session' ? 'this Session ID' : scope.kind === 'run' ? 'this run' : 'these runs'
  const sessions = (d && d.sessions) || []
  const nothing = !!d && !v.totals.tokens && !v.rows.some(r => r.acted)
  const sessionName = scope.kind === 'session' ? shortId(scope.sessionId) : undefined
  return (
    <div className="space-y-4" data-testid="comp-scoped">
      <ScopeBar scope={scope} setScope={setScope} view="compression" sessionName={sessionName} />
      {sc.error ? <div className="text-xs text-red-400 font-mono" data-testid="comp-scope-error">{scopeMissText(scope.kind, sc.error)}</div> : null}
      {sc.loading && !d && !sc.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading compression…</div> : null}
      {d ? (
        <>
          <div className="text-[11px] font-mono text-gray-400" data-testid="comp-scope-what">
            {scope.kind === 'session' ? `Session ID ${scope.sessionId}: ` : ''}{v.runCount} run{v.runCount === 1 ? '' : 's'}{d.family_count > v.runCount ? ` and ${d.family_count - v.runCount} subagent run${d.family_count - v.runCount === 1 ? '' : 's'}` : ''}, over {what === 'this run' ? 'its' : 'their'} whole life. A subagent run is counted with its parent.
            {scope.kind !== 'session' ? (
              <span className="ml-2" data-testid="comp-scope-session">
                {sessions.length ? sessions.map(id => (
                  <Link key={id} to={scopeUrl('/cost/savings', sessionScope(id))} className="text-cyan-300 hover:underline mr-2">Session ID {shortId(id)} →</Link>))
                  : <ReasonNoData reason="No Session ID recorded for this run: the agent did not send one. It is only a label, so the run itself is unaffected." compact />}
              </span>
            ) : null}
            {scope.kind === 'run' ? <Link to={`/runs/${scope.runId}`} className="ml-2 text-cyan-300 hover:underline" data-testid="comp-open-run">Open the run page →</Link> : null}
          </div>
          <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
            <StatTile label="Tokens saved" testid="comp-tokens" value={nothing ? 'none recorded' : fmtTokens(v.totals.tokens)} tone={v.totals.tokens ? 'text-emerald-300' : 'text-gray-400'}
              sub={v.totals.added ? `+${fmtTokens(v.totals.added)} added by stages that grew the input${v.totals.approx ? ' · includes estimates' : ''}` : v.totals.approx ? 'includes estimates from older traces' : `tokens removed before sending, ${what}`}
              guide={{ answers: `How many input tokens never reached the provider for ${what}`, watch: v.totals.added ? 'tokens added instead of saved' : undefined, healthy: !v.totals.added }} />
            <StatTile label="Dollars saved · estimate" testid="comp-usd" value={nothing ? 'none recorded' : fmtMoney(v.totals.usd)} tone={v.totals.usd ? 'text-emerald-300' : 'text-gray-400'} sub="at each request's blended input price"
              guide={{ answers: 'What the saved tokens were worth', watch: 'a fall with steady traffic', healthy: true }} />
            <StatTile label="Smaller by" testid="comp-pct" value={nothing ? 'needs data' : `${v.totals.pct.toFixed(1)}%`} sub="share of the uncompressed input that was removed"
              guide={{ answers: 'How much smaller the input got', watch: 'a falling share', healthy: true }} />
          </div>
          <StageTable rows={v.rows} g={g} manageWhy={manageWhy} empty="needs data: no pipeline steps recorded for these runs" />
          <Collapsible title="Savings by agent" defaultOpen={false} remember testid="comp-agents" count={`${v.agents.length} ${v.agents.length === 1 ? 'agent' : 'agents'}`}>
            <AgentBars agents={v.agents} empty="needs data: no per-agent savings recorded for these runs" />
            <Guide answers="Which agent saved the most in this scope?" watch="an expensive agent under 15% smaller" healthy={!v.agents.length} />
          </Collapsible>
          <Collapsible title="Runs behind these figures" defaultOpen={false} remember testid="comp-runs-behind" count={`${v.runs.length} ${v.runs.length === 1 ? 'run' : 'runs'}`}>
            {!v.runs.length ? <div className="text-xs text-gray-500 font-mono">No runs.</div> : (
              <table className="w-full text-xs font-mono">
                <thead className="text-gray-500"><tr><th className={th}>Run</th><th className={th}>Agent</th><th className={th}>Started</th><th className={th}>Subagents</th><th className={th}>Tokens saved</th><th className={th} /></tr></thead>
                <tbody>{v.runs.map(r => (
                  <tr key={r.id} className="border-t border-white/5 text-gray-300">
                    <td className={td}><Link to={r.to} className="text-cyan-300 hover:underline" title={r.id}>{r.title || shortId(r.id)}</Link> <span className="text-gray-600">{shortId(r.id)}</span></td>
                    <td className={td}>{r.client || '—'}</td><td className={td}>{fmtWhen(r.started)}</td><td className={td}>{r.subagents}</td>
                    <td className={td}>{fmtTokens(r.tokens)} · {fmtMoney(r.usd)}</td>
                    <td className={`${td} w-32`}><div className="h-2 bg-white/5 rounded" aria-hidden="true"><div className="h-2 rounded bg-emerald-400/70" style={{ width: `${r.bar}%` }} /></div></td>
                  </tr>))}</tbody>
              </table>
            )}
            <div className="text-[11px] font-mono text-gray-500" data-testid="comp-runs-note">{runsCapNote(v.runs.length, v.total)}</div>
            <Guide answers="Which runs account for the saving?" watch="one run holding most of the saving" healthy action={{ label: 'Open Runs', to: '/runs' }} />
          </Collapsible>
        </>
      ) : null}
    </div>
  )
}

/* The Savings tab's note, quality-bands section and dictionary section, exported so the Cost dashboard's panels draw the same markup. */
export function ActionsNote({ manageWhy }) {
  return (
  <div className="text-[10px] font-mono text-gray-600">Stage and level changes <InfoTip label="Why stage and level changes may be disabled">Enabling a stage and changing the level need the manage privilege on the namespace. {manageWhy}.</InfoTip> <NoCell id="comp.actions" label="Enable a stage or change the level: not available" /></div>
  )
}
export function BandsSection() {
  return (
  <Section title="Did compression hurt quality?" testid="comp-bands"
    guide={{ answers: 'Do heavily compressed requests score worse?', watch: 'a band scoring 0.05 or more below the lowest band', healthy: true }}>
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">{QUALITY_BANDS.map(b => (
      <div key={b} className="rounded border border-white/10 p-2 text-xs font-mono text-gray-300"><div>{b}</div><NoCell id="comp.bands" label="quality: no data" /></div>))}</div>
    <NoData id="comp.bands" />
    <div className="text-[11px] text-gray-500 font-mono">Verdict: cannot be given without the scores. The judge part of a score is an estimate.</div>
  </Section>
  )
}
export function DictionarySection({ dictTop }) {
  return (
  <Section title="Dictionary and budget (as today)" testid="comp-dictionary"
    guide={{ answers: 'Which phrases and sources use the most tokens?', watch: 'a source above 40% of the budget', action: { label: 'Open Budgets', to: '/cost/limits' } }}>
    {!dictTop.length ? <div className="text-xs text-gray-500 font-mono">No dictionary entries available.</div> : dictTop.map(d => (
      <div key={d.verbose} className="text-xs font-mono text-gray-300">Verbose: "{d.verbose}" becomes "{d.compact}" · {d.chars_saved} chars saved per use</div>))}
    <div className="text-[10px] font-mono text-gray-600"><Link to="/settings/dictionary" className="text-cyan-300 hover:underline">Open the Dictionary page →</Link> · <Link to="/cost/limits" className="text-cyan-300 hover:underline">Open the Budget page (global token budget, by source) →</Link></div>
  </Section>
  )
}

export default function Compression() {
  const [params, setParams] = useSearchParams()
  const parsed = useMemo(() => parseScope(params, { defaultRange: '24h' }), [params])
  const scope = supports('compression', parsed.kind) ? parsed : overallScope(parsed.range)
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const manageWhy0 = useIsAdmin() ? 'Edit via cc.config.json until config API lands' : MANAGE_REASON
  if (COUNTED.includes(scope.kind)) {
    return (
      <PageFrame
        heading={<h1 className="text-lg font-bold text-white">Compression &amp; efficiency</h1>}
        about={<>Tokens removed <InfoTip label="What this page shows">What AgentQila removed before the model saw it, for {scope.kind === 'session' ? 'one Session ID' : scope.kind === 'run' ? 'one run' : 'a few runs'}. Dollar figures are estimates.</InfoTip></>}
      >
        <ScopedCompression scope={scope} setScope={setScope} manageWhy={manageWhy0} />
      </PageFrame>
    )
  }
  return <OverallCompression scope={scope} setScope={setScope} />
}

function OverallCompression({ scope, setScope }) {
  const range = scope.range
  const hours = rangeHours(range)
  const since = useMemo(() => hourAlignedSince(hours), [hours]) // hour-aligned so the Cost headline's 30-day read is the same request
  const [ov] = useLoad(() => sharedJson(`/api/overview?since=${encodeURIComponent(since)}`, fetchJson, readContextKey()), [since], { swr: `/api/overview?window=${range}` })
  const [br] = useLoad(() => fetchJson(`/api/compression-breakdown?range=${range}`), [range], { soft: null, swr: `/api/compression-breakdown?range=${range}` })
  const [tr] = useLoad(() => fetchJson(seriesUrl('tokens_saved', range)), [range], { soft: null, swr: seriesUrl('tokens_saved', range) })
  const [dict] = useLoad(() => fetchJson('/api/dictionary'), [], { soft: null })
  const [reach] = useLoad(() => fetchJson(`/api/compression/scope?range=${range}`), [range], { soft: null, swr: `/api/compression/scope?range=${range}` })
  const [shadow] = useLoad(() => fetchJson(`/api/compression/shadow?range=${range}`), [range], { soft: null, swr: `/api/compression/shadow?range=${range}` })
  const isAdmin = useIsAdmin()
  const [by, setBy] = useState('agent')
  const rows = useMemo(() => stageRows(ov.data && ov.data.graph && ov.data.graph.nodes), [ov.data])
  const t = totals(ov.data && ov.data.compression)
  const agents = useMemo(() => agentRows(br.data && br.data.by_agent), [br.data])
  const g = pageGuide(rows)
  const idle = useMemo(() => eligibleRows(rows), [rows])
  const dictTop = useMemo(() => dictionaryTop(dict.data), [dict.data])
  const manageWhy = isAdmin ? 'Edit via cc.config.json until config API lands' : MANAGE_REASON
  const loaded = !!ov.data
  const nothing = loaded && !t.tokens && !rows.some(r => r.acted)
  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">Compression &amp; efficiency<StoryTip story={savingsStory(ov.data && ov.data.compression)} testid="savings-story" /></h1>}
      about={<>Tokens removed <InfoTip label="What this page shows">What AgentQila removed before the model saw it, and which stage did the work. Dollar figures are estimates.</InfoTip></>}
      chips={<UpdatedAgo loads={[ov, br, tr, reach, shadow]} />}
    >
      <LoadNotes loads={[['compression breakdown', br], ['tokens-saved trend', tr], ['dictionary', dict], ['what compression could touch', reach], ['what compression would save', shadow]]} />
      <ScopeBar scope={scope} setScope={setScope} view="compression" note="This is an overall total: it adds up every run in the range. Pick a run or Session ID to see where the figures come from." />
      {ov.error ? <div className="text-xs text-red-400 font-mono">Could not load compression: {ov.error}</div> : null}
      {!loaded && !ov.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading compression…</div> : null}
      {loaded ? (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
            <StatTile label="Tokens saved" testid="comp-tokens" value={nothing ? 'none yet' : fmtTokens(t.tokens)} tone={t.tokens ? 'text-emerald-300' : 'text-gray-400'}
              sub={t.added ? `+${fmtTokens(t.added)} added by stages that grew the input${t.approx ? ' · includes estimates' : ''}` : t.approx ? 'includes estimates from older traces' : 'tokens removed before sending'}
              trend={{ values: sparkValues(tr.data), higherIsBetter: true }}
              guide={{ answers: 'How many input tokens never reached the provider', watch: t.added ? 'tokens added instead of saved' : undefined, healthy: !t.added, action: { label: 'Open Runs', to: '/runs' } }} />
            <StatTile label="Dollars saved · estimate" testid="comp-usd" value={nothing ? 'none yet' : fmtMoney(t.usd)} tone={t.usd ? 'text-emerald-300' : 'text-gray-400'} sub="at each request's blended input price"
              guide={{ answers: 'What the saved tokens were worth', watch: 'a fall with steady traffic', healthy: true }} />
            <StatTile label="Smaller by" testid="comp-pct" value={nothing ? 'needs data' : `${t.pct.toFixed(1)}%`} sub="share of the uncompressed input that was removed"
              guide={{ answers: 'How much smaller the input got', watch: 'a falling share', healthy: true }} />
            <StatTile label="Requests touched" testid="comp-touched" value="No data available" tone="text-gray-400" sub="share of requests a stage changed"
              guide={{ answers: 'How many requests had something to compress?', watch: 'more than 20% of tokens untouched', healthy: true }}>
              <div className="mt-1"><NoData id="comp.touched" compact /></div>
            </StatTile>
            <StatTile label="Quality change" testid="comp-quality" value="No data available" tone="text-gray-400" sub="score of compressed against uncompressed"
              guide={{ answers: 'Did compression hurt quality?', watch: 'a drop of 0.05 or more', healthy: true }}>
              <div className="mt-1"><NoData id="comp.bands" compact /></div>
            </StatTile>
            <StatTile label="Stages acting" testid="comp-stages" value={`${rows.filter(r => r.acted).length} of ${rows.length}`} sub="compression stages that changed at least one request"
              guide={{ answers: 'Which levers are in use', watch: g.watch, healthy: g.healthy, action: g.action }} />
          </div>

          <Collapsible title="Tokens saved over time" defaultOpen={false} remember testid="comp-trend" count={fmtTokens(t.tokens)}>
            <TrendChart points={chartPoints(tr.data)} range={range} spanHours={spanHours(tr.data)} higherIsBetter />
          </Collapsible>

          <StageTable rows={rows} g={g} manageWhy={manageWhy} empty="needs data: no pipeline steps recorded in this range" />

          <CapabilityGate id="ui:compression-reach" what="What compression could touch"><ReachSection reach={reach} /></CapabilityGate>
          <CapabilityGate id="feature:compression-shadow" what="What compression would save"><ShadowSection shadow={shadow} /></CapabilityGate>

          <ActionsNote manageWhy={manageWhy} />

          <Section title="Where nothing was eligible" testid="comp-idle" hint={<>Looked at, not changed <InfoTip label="What eligible means">Requests a stage looked at and did not change (ran minus acted)</InfoTip></>}
            guide={{ answers: 'Where did compression not act, and why?', watch: 'more than 20% of tokens untouched', healthy: !idle.length, action: { label: 'Review runs where it did not act', to: '/runs' } }}>
            {!idle.length ? <div className="text-xs text-gray-500 font-mono">Every request a stage looked at was changed.</div> : idle.map(i => (
              <div key={i.id} className="flex flex-wrap gap-x-4 border-t border-white/5 py-1.5 text-xs font-mono text-gray-300">
                <span className="w-40 text-white">{i.label}</span><span className="w-44">{i.n.toLocaleString('en-US')} requests</span><NoCell id="comp.idle" label="why: reason not recorded" />
              </div>))}
            <NoData id="comp.idle" compact />
          </Section>

          <BandsSection />

          <Collapsible title={`Savings by ${by === 'agent' ? 'agent' : 'namespace'}`} defaultOpen={false} remember testid="comp-agents" count={by === 'agent' ? `${agents.length} ${agents.length === 1 ? 'agent' : 'agents'}` : undefined}
            actions={<Seg label="" value={by} onChange={setBy} options={[{ id: 'agent', label: 'Agent' }, { id: 'ns', label: 'Namespace' }]} />}>
            {by === 'ns' ? <NoData id="comp.byns" /> : !agents.length ? <div className="text-xs text-gray-500 font-mono">needs data: no per-agent savings recorded in this range</div> : (
              <><AgentBars agents={agents} />{br.data && br.data.truncated ? <div className="text-[11px] text-gray-500 font-mono" data-testid="comp-agents-cut">showing top {br.data.shown || agents.length} agents by tokens saved</div> : null}</>
            )}
            <Guide answers="Who saves the most, and who saves almost nothing?" watch="an expensive agent under 15% smaller" healthy={!agents.length} action={{ label: 'Open Runs', to: '/runs' }} />
          </Collapsible>

          <DictionarySection dictTop={dictTop} />
        </>
      ) : null}
    </PageFrame>
  )
}
