import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { arr, num, fmtWhen, runTabUrl, fetchJson } from '../../runsShared'

/* Injection group of the Safety tab: text that matched an injection rule, by where it came from (external tool,
   local read, user message) and what was done (block withholds it from the model, warn records it and passes it on).
   Counts and the newest events come from GET /api/runs/{id}/injection (counted in Rust); never the matched text. */
const CLASSES = [
  ['external', 'External', 'web, MCP, agent answers, unknown tools'],
  ['local_read', 'Local read', 'files and local commands: Read, Grep, Glob, Bash'],
  ['user', 'User', 'your own messages'],
]
const ACTIONS = ['block', 'warn']

const whenOf = (ts) => (ts ? fmtWhen(new Date(num(ts) * 1000).toISOString()) : '')

export default function RunInjectionGroup({ runId, refresh }) {
  const [state, setState] = useState({ runId: null, data: null })
  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/injection`)
      .then((d) => { if (!dead) setState({ runId, data: d }) })
      .catch(() => { if (!dead) setState({ runId, data: null }) })
    return () => { dead = true }
  }, [runId, refresh])
  const d = state.runId === runId ? state.data : null
  if (!d) return null
  const total = num(d.total)
  const byClass = d.by_class || {}
  const newest = arr(d.newest)
  return (
    <section className="space-y-2" data-testid="injection-group" aria-label="Injection">
      <h2 className="text-xs font-mono font-bold text-gray-300">Injection <span className="font-normal text-gray-500">— {total ? `${total} event${total === 1 ? '' : 's'}` : 'none in this run'}</span></h2>
      {total ? (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            {CLASSES.map(([id, label, hint]) => {
              const c = byClass[id] || {}
              return (
                <div key={id} className="glass-card p-2" data-testid={`injection-${id}`}>
                  <div className="cc-text-label font-mono text-gray-300 font-bold">{label}</div>
                  <div className="cc-text-meta font-mono text-gray-500">{hint}</div>
                  <div className="cc-text-label font-mono mt-1 flex gap-3">
                    {ACTIONS.map((a) => <span key={a} className={a === 'block' && num(c[a]) ? 'text-red-400 font-bold' : 'text-gray-400'}>{num(c[a])} {a === 'block' ? 'blocked' : 'warned'}</span>)}
                  </div>
                </div>
              )
            })}
          </div>
          <div className="cc-text-label font-mono text-gray-500" data-testid="injection-explain">
            Text that looks like an instruction to the model was found. From outside tools it is withheld (blocked). From the files and commands on this machine it is recorded and passed on (warned).
            To change that, allow-list a source or switch a rule to warn: set the rule's <span className="text-gray-300">local_read_action</span> or the <span className="text-gray-300">local_read_tools</span> list in the guardrail YAML (CC_GUARDRAILS_YAML).
          </div>
          <ul className="space-y-1" data-testid="injection-newest">
            {newest.map((e, i) => (
              <li key={i} className="flex items-center gap-3 cc-text-label font-mono text-gray-400 flex-wrap">
                <span>{whenOf(e.timestamp)}</span>
                {num(e.turn_seq) ? <Link to={runTabUrl(runId, 'timeline', { turn: e.turn_seq })} className="text-cyan-300 hover:underline">turn {num(e.turn_seq)}</Link> : <span>turn unknown</span>}
                <span className={e.action_taken === 'block' ? 'text-red-400 font-bold' : 'text-amber-300'}>{e.action_taken}</span>
                <span className="text-gray-200">{e.rule_name}</span>
                <span>{e.source_name || e.source_type}</span>
                <span className="cc-text-meta text-gray-500">{e.source_class}</span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </section>
  )
}
