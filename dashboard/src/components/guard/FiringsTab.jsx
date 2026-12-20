import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import { arr, errText, fetchJson } from '../../runsShared'
import { firingRow, firingsUrl } from '../../ruleBuilder'
import useTableFilter from '../ds/TableFilter'
import { isScoped, scopeQuery, withScopeQuery, scopeWhat, scopedMissText, runLinks, firingRunIds } from '../../ds/pageScope'

const field = 'bg-black/30 border border-white/10 rounded px-1 py-0.5'

/* Rule firings, newest first (as the API returns them), each linking to its run. */
export default function FiringsTab({ scope }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [rule, setRule] = useState('')
  const [state, setState] = useState({ data: null, error: null })
  const url = withScopeQuery(firingsUrl({ rule, limit: 200 }), scope) // overall: the URL is exactly as before
  useEffect(() => { setState({ data: null, error: null }) }, [scope && scope.kind, scopeQuery(scope)]) // a new scope never shows the old one's rows
  useEffect(() => {
    let dead = false
    fetchJson(url).then((d) => { if (!dead) setState({ data: arr(d.firings), error: null }) }).catch((e) => { if (!dead) setState((c) => ({ data: c.data, error: errText(e) })) })
    return () => { dead = true }
  }, [url, debounced])
  const rows = (state.data || []).map(firingRow)
  const f = useTableFilter(rows, ['when', 'rule', 'trigger', 'mode', 'outcome', 'actions', 'matched', 'runId'], { noun: 'firing' })
  const scoped = isScoped(scope)
  const behind = scoped ? runLinks(firingRunIds(state.data), 0) : null
  return (
    <div className="glass-card p-3 text-xs font-mono space-y-2">
      <label>rule id <input aria-label="filter firings by rule" className={`${field} w-48`} value={rule} placeholder="all rules" onChange={(e) => setRule(e.target.value.trim())} /></label>
      {scoped ? <div className="text-gray-400" data-testid="firings-scope-what">Firings of {scopeWhat(scope)} and their subagent runs, over their whole life (newest 200).</div> : null}
      {state.data === null && state.error ? <div className="text-red-400">{scoped ? scopedMissText(scope.kind, state.error, 'firings') : `Could not load: ${state.error}`}</div> : null}
      {state.data !== null && !rows.length ? <div className="text-gray-500">{scoped ? 'No rule fired for these runs.' : 'No firings yet.'}</div> : null}
      {f.bar}
      <table className="w-full">
        <tbody>
          {f.shown.map((r) => (
            <tr key={r.key} data-testid={`firing-row-${r.key}`} className="border-b border-white/5 text-gray-300 align-top">
              <td className="py-1 pr-2 whitespace-nowrap">{r.when}</td>
              <td className="pr-2">{r.rule}<div className="text-[10px] text-gray-500">{r.trigger} · {r.mode}</div></td>
              <td className="pr-2">{r.outcome}<div className="text-[10px] text-gray-500">{r.actions}</div></td>
              <td className="pr-2 text-gray-400">{r.matched}</td>
              <td>{r.runUrl ? <Link to={r.runUrl} className="text-cyan-300 hover:underline">{r.runId.slice(0, 8)}</Link> : null}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {behind && behind.links.length ? (
        <div className="text-gray-500" data-testid="firings-runs-behind">
          Runs in these rows:{' '}
          {behind.links.map((l) => <Link key={l.id} to={l.to} className="text-cyan-300 hover:underline mr-2" title={l.id}>{l.short}</Link>)}
          <div>{behind.note}</div>
        </div>
      ) : null}
    </div>
  )
}
