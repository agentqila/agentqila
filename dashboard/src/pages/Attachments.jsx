import React, { useMemo } from 'react'
import { useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import { Section, TH, TD } from '../components/ds/Wf'
import EmptyState from '../components/ds/EmptyState'
import InfoTip from '../components/ds/InfoTip'
import { fetchJson } from '../runsShared'
import ScopeBar from '../components/ds/ScopeBar'
import { orgScope, orgScopeUrl } from '../ds/orgScope'
import { withScope } from '../ds/scope'
import { attachmentsModel } from '../ds/attachmentsView'
import { attachmentsStory } from '../ds/tabStories'
import StoryTip from '../components/ds/StoryTip'
import LevelStamp from '../components/ds/LevelStamp'
import PageFrame from '../components/ds/PageFrame'

/* Attachments: how many files were uploaded and how often they were included in requests (estimates are labelled). */
export default function Attachments() {
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => orgScope(params, 'attachments'), [params])
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const url = useMemo(() => orgScopeUrl('attachments', scope), [scope]) // once per scope: the default clock would make a new URL every render, and a refetch loop
  const [sum] = useLoad(() => fetchJson(url), [url])
  const m = useMemo(() => attachmentsModel(sum.data), [sum.data])
  let body
  if (sum.error) body = <div className="text-xs text-red-400 font-mono" data-testid="attachments-error">Could not load attachments: {sum.error}</div>
  else if (sum.loading && !m) body = <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading attachments…</div>
  else if (!m) body = <div className="text-xs text-red-400 font-mono">The server answered with something this page cannot read.</div>
  else if (m.empty) body = <EmptyState testid="attachments-empty" title="No attachments in this range" body="No file uploads or inclusions were recorded in this window." />
  else {
    body = (
      <>
        <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
          {m.tiles.map(t => (
            <div key={t.key} className="glass-card p-3 text-xs font-mono" data-testid={`attachments-${t.key}`}>
              <div className="text-[10px] uppercase tracking-wider text-gray-500">{t.label}</div>
              <div className="text-lg font-bold text-white mt-1">{t.value}</div>
              <div className="text-[10px] text-gray-500 mt-1">{t.sub}</div>
            </div>
          ))}
        </div>
        <Section title="Token estimate" testid="attachments-estimate"
          hint={<>Estimated, not measured <InfoTip label="What the estimate is">{m.note}</InfoTip></>}>
          <div className="text-xs font-mono text-gray-300">
            {m.estimate.tokens === null ? 'Not available for this range.' : <>About <b className="text-white">{m.estimate.tokens}</b> tokens across inclusions.</>}
            {' '}{m.estimate.mapped} mapped, {m.estimate.estimated} estimated, {m.estimate.unavailable} unavailable (not counted as zero).
            {m.repeatShare ? <> {m.repeatShare} of inclusions were files already sent before.</> : null}
          </div>
        </Section>
        {m.blocks.length ? (
          <Section title="Where files were included" testid="attachments-blocks" hint="Inclusions by message block.">
            <table className="w-full text-xs font-mono">
              <thead><tr><th className={TH}>Block</th><th className={TH}>Inclusions</th></tr></thead>
              <tbody>{m.blocks.map(b => <tr key={b.block} className="border-t border-white/5 text-gray-300"><td className={TD}>{b.block}</td><td className={TD}>{b.n.toLocaleString('en-US')}</td></tr>)}</tbody>
            </table>
          </Section>
        ) : null}
      </>
    )
  }
  return (
    <div className="space-y-4" data-testid="attachments-page">
      <PageFrame title="Attachments" heading={<h1 className="text-lg font-bold text-white">Attachments</h1>} about="Files agents sent to the model and how often the same file was sent again."
        chips={<StoryTip story={attachmentsStory(m)} testid="attachments-story" />} />
      <LevelStamp data={sum.data} />
      <ScopeBar scope={scope} setScope={setScope} view="attachments" note="Attachments are read for the whole life of a run or Session ID, subagent runs included." />
      {body}
    </div>
  )
}
