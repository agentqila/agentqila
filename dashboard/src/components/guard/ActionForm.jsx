import React from 'react'
import { arr } from '../../runsShared'
import { actionsForRule, actionDef, newAction, setParam, valueText, errorsAt, CACHE_WARNING } from '../../ruleBuilder'

const field = 'bg-black/30 border border-white/10 rounded px-1 py-0.5 disabled:opacity-50'
const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'

export default function ActionForm({ rule, setRule, cat, byField }) {
  const defs = actionsForRule(cat, rule)
  const then = arr(rule.then)
  const setThen = (list) => setRule({ ...rule, then: list })
  const put = (i, a) => setThen(then.map((x, j) => (j === i ? a : x)))
  return (
    <div className="space-y-1">
      {then.map((a, i) => {
        const def = actionDef(cat, a.action)
        const allowed = defs.some((d) => d.name === a.action)
        return (
          <div key={i}>
            <div className="flex flex-wrap gap-1 items-center">
              <select aria-label={`action ${i + 1}`} className={field} value={a.action} onChange={(e) => put(i, newAction(actionDef(cat, e.target.value)))}>
                {allowed ? null : <option value={a.action}>{a.action} (not allowed on this trigger)</option>}
                {defs.map((d) => <option key={d.name} value={d.name}>{d.label}</option>)}
              </select>
              {arr(def && def.params).map((p) => (arr(p.values).length ? (
                <select key={p.name} aria-label={`action ${i + 1} ${p.name}`} className={field} value={valueText(a[p.name] ?? p.default)} onChange={(e) => put(i, setParam(a, p, e.target.value))}>
                  {p.values.map((v) => <option key={v} value={v}>{p.name}: {v}</option>)}
                </select>
              ) : (
                <input key={p.name} aria-label={`action ${i + 1} ${p.name}`} className={`${field} w-32`} value={valueText(a[p.name])}
                  placeholder={p.required ? p.name : `${p.name} (optional${p.default !== null && p.default !== undefined ? `, ${p.default}` : ''})`}
                  onChange={(e) => put(i, setParam(a, p, e.target.value))} />
              )))}
              <button type="button" className={btn} onClick={() => setThen(then.filter((_, j) => j !== i))}>remove</button>
            </div>
            {def && def.cache_cost_warning ? <div className="text-amber-300 text-[10px]">{CACHE_WARNING}</div> : null}
            {errorsAt(byField, `then[${i}]`).map((m, k) => <div key={k} className="text-red-400 text-[10px]">{m}</div>)}
          </div>
        )
      })}
      {defs.length ? <button type="button" className={btn} onClick={() => setThen([...then, newAction(defs[0])])}>+ action</button> : null}
    </div>
  )
}
