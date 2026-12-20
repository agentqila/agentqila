import React, { useMemo } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import { Pill, Section, TH, TD } from '../components/ds/Wf'
import EmptyState from '../components/ds/EmptyState'
import InfoTip from '../components/ds/InfoTip'
import useTableFilter from '../components/ds/TableFilter'
import { fetchJson } from '../runsShared'
import ScopeBar from '../components/ds/ScopeBar'
import { decisionsModel } from '../ds/toolDecisionsView'
import { toolDecisionsStory } from '../ds/tabStories'
import StoryTip from '../components/ds/StoryTip'
import LevelStamp from '../components/ds/LevelStamp'
import { orgScope, orgScopeUrl } from '../ds/orgScope'
import { withScope } from '../ds/scope'
import { paramTool } from '../ds/guardStory'
import { ToolGraphs, GraphsHiddenNote } from '../components/guard/GuardCharts'

const Tile = ({ label, value, sub }) => (
  <div className="glass-card p-3 text-xs font-mono">
    <div className="text-[10px] uppercase tracking-wider text-gray-500">{label}</div>
    <div className="text-lg font-bold text-white mt-1">{value ?? 'Not recorded'}</div>
    <div className="text-[10px] text-gray-500 mt-1">{sub}</div>
  </div>
)

/* What happened to the tools agents asked to use: approved, refused (by the user, a rule or a hook) or failed. */
export default function ToolDecisions() {
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => orgScope(params, 'tooldecisions'), [params])
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const url = useMemo(() => orgScopeUrl('tool-decisions', scope), [scope]) // once per scope: the default clock would make a new URL every render, and a refetch loop
  const [sum] = useLoad(() => fetchJson(url), [url])
  const m = useMemo(() => decisionsModel(sum.data), [sum.data])
  const f = useTableFilter(m ? m.tools : [], ['tool', 'word'], { noun: 'tool', label: 'Filter tools', initial: paramTool(params) })
  let body
  if (sum.error) body = <div className="text-xs text-red-400 font-mono" data-testid="tool-decisions-error">Could not load tool decisions: {sum.error}</div>
  else if (sum.loading && !m) body = <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading tool decisions…</div>
  else if (!m) body = <div className="text-xs text-red-400 font-mono">The server answered with something this page cannot read.</div>
  else if (m.empty) body = <EmptyState testid="tool-decisions-empty" title={scope.kind === 'overall' ? 'No tool decisions in this range' : 'No tool decisions for this scope'} body={m.note || 'Nothing was recorded in this window.'} />
  else {
    body = (
      <>
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <Tile label="Decisions" value={m.total.toLocaleString('en-US')} sub={`tool calls decided${m.dataSince ? ` · ${m.dataSince}` : ''}`} />
          <Tile label="Refused" value={m.rate} sub="by the user, a rule or a hook" />
          <Tile label="Ran and failed" value={m.failed.toLocaleString('en-US')} sub="includes refusal wordings not yet recognised" />
          <Tile label="Approval to result" value={m.gap.p50 ? `${m.gap.p50} / ${m.gap.p95}` : null} sub={`median / 95th percentile, ${m.gap.requests} requests`} />
        </div>
        <Section title="By outcome" testid="tool-decisions-outcomes"
          hint={<>What became of each call <InfoTip label="What outcomes mean">Refused means the user said no, a rule denied it or a hook denied it. Ran and failed also counts refusals whose wording the classifier does not know.</InfoTip></>}>
          <table className="w-full text-xs font-mono">
            <thead><tr><th className={TH}>Outcome</th><th className={TH}>Calls</th><th className={TH}>Share</th></tr></thead>
            <tbody>{m.outcomes.map(o => (
              <tr key={o.outcome} className="border-t border-white/5 text-gray-300">
                <td className={TD}><Pill tone={o.refused ? 'warn' : o.outcome === 'approved' ? 'ok' : 'plain'}>{o.word}</Pill></td>
                <td className={TD}>{o.n.toLocaleString('en-US')}</td>
                <td className={TD}>{o.share === null ? '-' : `${(o.share * 100).toFixed(1)}%`}</td>
              </tr>))}</tbody>
          </table>
        </Section>
        <Section title="By tool" testid="tool-decisions-tools" hint={`Tool names are shown as the client sent them.${m.toolsCut ? ` ${m.toolsCut}.` : ''}`}>
          {f.bar}
          <table className="w-full text-xs font-mono">
            <thead><tr><th className={TH}>Tool</th><th className={TH}>Outcome</th><th className={TH}>Calls</th></tr></thead>
            <tbody>{f.shown.slice(0, 100).map(t => (
              <tr key={t.key} className="border-t border-white/5 text-gray-300">
                <td className={TD}>{t.tool}</td>
                <td className={TD}><Pill tone={t.refused ? 'warn' : t.outcome === 'approved' ? 'ok' : 'plain'}>{t.word}</Pill></td>
                <td className={TD}>{t.n.toLocaleString('en-US')}</td>
              </tr>))}</tbody>
          </table>
          {f.shown.length > 100 ? <div className="text-[11px] text-gray-500 font-mono">Showing the first 100 of {f.shown.length}. Filter to narrow.</div> : null}
        </Section>
      </>
    )
  }
  return (
    <div className="space-y-4" data-testid="tool-decisions-page">
      <PageFrame title="Tool decisions" heading={<h1 className="text-lg font-bold text-white">Tool decisions</h1>}
        about="Which tools agents were allowed to use, which were refused and by whom, and which ran and failed."
        chips={<StoryTip story={toolDecisionsStory(m)} testid="tool-decisions-story" />} />
      <LevelStamp data={sum.data} />
      <ScopeBar scope={scope} setScope={setScope} view="tooldecisions" note="Tool decisions are read for the whole life of a run or Session ID, subagent runs included." />
      {scope.kind === 'overall' ? <ToolGraphs /> : <GraphsHiddenNote />}
      {body}
    </div>
  )
}
