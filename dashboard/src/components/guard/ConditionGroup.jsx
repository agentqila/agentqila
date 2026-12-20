import React from 'react'
import { kids, groupKind, metricsFor, metricDef, opsFor, coerceValue, valueText, condField, errorsAt, updateAt, removeAt, toggleNot, addLeaf, addGroup, setGroupKind } from '../../ruleBuilder'

const field = 'bg-black/30 border border-white/10 rounded px-1 py-0.5 disabled:opacity-50'
const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'
const MAX_DEPTH = 7 // the engine allows 8 levels; the root group is one
const name = (path) => `condition ${path.map((i) => i + 1).join('.')}`

function Leaf({ leaf, path, ctx }) {
  const { cat, trigger, when, setWhen, byField } = ctx
  const def = metricDef(cat, leaf.metric)
  const ops = opsFor(cat, leaf.metric)
  const set = (patch) => setWhen(updateAt(when, path, (l) => ({ ...l, ...patch })))
  const errs = errorsAt(byField, condField(when, path))
  return (
    <div>
      <div className="flex flex-wrap gap-1 items-center">
        <select aria-label={`${name(path)} metric`} className={field} value={leaf.metric} onChange={(e) => set({ metric: e.target.value })}>
          {!def ? <option value={leaf.metric}>{leaf.metric} (unknown)</option> : null}
          {metricsFor(cat, trigger).map((g) => (
            <optgroup key={g.group} label={g.group}>
              {g.metrics.map((m) => <option key={m.name} value={m.name}>{m.label} ({m.name})</option>)}
            </optgroup>
          ))}
        </select>
        <select aria-label={`${name(path)} op`} className={field} value={leaf.op} onChange={(e) => set({ op: e.target.value })}>
          {ops.includes(leaf.op) ? null : <option value={leaf.op}>{leaf.op}</option>}
          {ops.map((o) => <option key={o} value={o}>{o}</option>)}
        </select>
        {def && def.type === 'bool' && leaf.op !== 'in' ? (
          <select aria-label={`${name(path)} value`} className={field} value={valueText(leaf.value)} onChange={(e) => set({ value: coerceValue('bool', leaf.op, e.target.value) })}>
            <option value="true">true</option><option value="false">false</option>
          </select>
        ) : (
          <input aria-label={`${name(path)} value`} className={`${field} w-40`} value={valueText(leaf.value)}
            placeholder={leaf.op === 'in' ? 'a, b, c' : def && def.unit ? def.unit : 'value'}
            onChange={(e) => set({ value: coerceValue(def ? def.type : 'string', leaf.op, e.target.value) })} />
        )}
        <label className="text-gray-500"><input type="checkbox" checked={ctx.negated} onChange={() => setWhen(toggleNot(when, path))} /> not</label>
        <button type="button" className={btn} onClick={() => setWhen(removeAt(when, path))}>remove</button>
      </div>
      {errs.map((m, i) => <div key={i} className="text-red-400 text-[10px]">{m}</div>)}
    </div>
  )
}

export default function ConditionGroup({ node, path, ctx, depth = 0 }) {
  const { when, setWhen, byField } = ctx
  const kind = groupKind(node)
  const errs = path.length || depth ? errorsAt(byField, condField(when, path)) : errorsAt(byField, 'when')
  return (
    <div className={depth ? 'border-l border-white/10 pl-2 space-y-1' : 'space-y-1'}>
      <div className="flex gap-1 items-center text-gray-400">
        <select aria-label={`${path.length ? name(path) : 'conditions'} group`} className={field} value={kind} onChange={(e) => setWhen(setGroupKind(when, path, e.target.value))}>
          <option value="all">all of</option><option value="any">any of</option>
        </select>
        {path.length ? <label><input type="checkbox" checked={ctx.negated} onChange={() => setWhen(toggleNot(when, path))} /> not</label> : null}
        {path.length ? <button type="button" className={btn} onClick={() => setWhen(removeAt(when, path))}>remove group</button> : null}
      </div>
      {errs.map((m, i) => <div key={i} className="text-red-400 text-[10px]">{m}</div>)}
      {kids(node).map((raw, i) => {
        const negated = groupKind(raw) === 'not'
        const inner = negated ? raw.not : raw
        const p = [...path, i]
        const sub = { ...ctx, negated }
        return groupKind(inner) === 'all' || groupKind(inner) === 'any'
          ? <ConditionGroup key={i} node={inner} path={p} ctx={sub} depth={depth + 1} />
          : <Leaf key={i} leaf={inner} path={p} ctx={sub} />
      })}
      <div className="flex gap-1">
        <button type="button" className={btn} onClick={() => setWhen(addLeaf(when, path))}>+ condition</button>
        {depth < MAX_DEPTH ? <button type="button" className={btn} onClick={() => setWhen(addGroup(when, path))}>+ group</button> : null}
      </div>
    </div>
  )
}
