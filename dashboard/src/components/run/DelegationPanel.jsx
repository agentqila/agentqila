import React, { useEffect, useMemo, useState } from 'react'
import { useStore } from '../../store'
import { fetchJson, errText } from '../../runsShared'
import {
  headline, orchestratorText, parallelGroups, coverageNotes, shapeNotes, figuresByRun, fmtCost, NO_SUBAGENTS, COST_FOOTNOTE,
} from '../../ds/delegation'
import { planClause, panelRows, MATCH_HINT } from '../../ds/planPanel'

/* Run page, Agents tab: one action headline, the plan panel (GET /api/runs/{id}/plan) and the delegation figures
   (GET /api/runs/{id}/delegation). Every figure is the server's; the words are ds/delegation.js and ds/planPanel.js.
   `onFigures` hands the per-node "$cost · time" lines to the agent map. Partial answers are separate notes, never
   one "truncated". */
export default function DelegationPanel({ runId, onFigures }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [state, setState] = useState({ runId: null, tree: null, plan: null, error: null, planError: '' })
  useEffect(() => {
    let live = true
    Promise.allSettled([fetchJson(`/api/runs/${runId}/delegation`), fetchJson(`/api/runs/${runId}/plan`)])
      .then(([t, p]) => {
        if (!live) return
        if (t.status !== 'fulfilled') {  // no tree: keep what was shown
          setState((cur) => ({ runId, tree: cur.runId === runId ? cur.tree : null, plan: cur.runId === runId ? cur.plan : null, error: errText(t.reason), planError: '' }))
          return
        }
        // a failed /plan never hides the tree: the plan panel says it could not be read
        setState({ runId, tree: t.value, plan: p.status === 'fulfilled' ? p.value : null, error: null,
          planError: p.status === 'fulfilled' ? '' : errText(p.reason) })
      })
    return () => { live = false }
  }, [runId, debounced])
  const cur = state.runId === runId ? state : { tree: null, plan: null, error: state.error, planError: '' }
  const { tree, plan, planError } = cur
  const figures = useMemo(() => (tree && tree.available ? figuresByRun(tree) : null), [tree])
  useEffect(() => { if (onFigures) onFigures(figures) }, [figures, onFigures])
  const rows = useMemo(() => panelRows(plan), [plan])
  if (cur.error && !tree) return <div className="text-xs text-gray-500 font-mono">Delegation figures are not available: {cur.error}</div>
  if (!tree) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading delegation…</div>
  if (tree.available === false) return <div className="text-xs text-gray-500 font-mono">{tree.reason}</div>
  const notes = coverageNotes(tree)  // the plan read cuts at the same family, so one set of notes
  const par = parallelGroups(tree.root)
  return (
    <section role="group" aria-label="Delegation and plan" className="glass-card p-4 space-y-2 font-mono">
      <h3 className="text-sm font-bold text-white">{headline(tree, plan, planClause) || NO_SUBAGENTS}</h3>
      <div className="text-[11px] text-gray-400 flex gap-x-3 flex-wrap">
        <span>{orchestratorText(tree.orchestrator_share)}</span>
        {tree.subagents ? <span>depth {tree.depth} · widest fan-out {tree.max_fan_out}</span> : null}
        {par.length ? <span>{par.join(' · ')}</span> : null}
        <span>est. cost {fmtCost(tree.family_cost_usd)} over all descendants</span>
      </div>
      {planError ? <div className="text-[11px] text-amber-300">The plan could not be read: {planError}</div> : null}
      {plan && plan.available === false ? <div className="text-[11px] text-gray-500">{plan.reason || 'Plan figures are not available.'}</div> : null}
      {plan && plan.available ? (
        <div className="text-[11px] text-gray-300 space-y-0.5" aria-label="plan panel">
          {rows.rows.map((r) => (
            <div key={r.run_id}>
              <span className="text-gray-500">{r.label}: </span>{r.line}
              {r.findings.map((f) => <span key={f} className="ml-2 text-amber-300">· {f}</span>)}
            </div>
          ))}
          {rows.unrecorded && rows.rows.length ? <div className="text-gray-500">{rows.unrecorded} run{rows.unrecorded === 1 ? '' : 's'} without a recorded plan</div> : null}
          {!rows.rows.length ? <div className="text-gray-500">{plan.note || 'plan not recorded for this run'}</div> : null}
          {rows.rows.length ? <div className="text-gray-500 text-[10px]">{MATCH_HINT}</div> : null}
        </div>
      ) : null}
      {[...notes.map((n) => [n.code, n.text]), ...shapeNotes(tree).map((t, i) => [`shape${i}`, t])].map(([code, t]) => (
        <div key={code} className="text-[10px] text-amber-300">{t}</div>
      ))}
      <div className="text-[10px] text-gray-500">Each node: its own model calls' cost · its own time (model / tools / idle). {tree.attribution}. {COST_FOOTNOTE}</div>
    </section>
  )
}
