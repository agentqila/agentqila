import React, { useState } from 'react'
import NoData from '../ds/NoData'
import { BREAK_METRICS, BREAK_OPS } from '../../ds/debug'
import { ACTION_RESULT, ACTION_WORDS, MANAGE_REASON, SCOPE_CHOICES, TRIGGER_CHOICES, breakpointState, breakpointWords, buildBreakpointV2, heldWhat, scopeChoices } from '../../ds/debugView'
import Alert from '../ds/Alert'

export const btn = 'px-2 py-0.5 rounded border border-white/10 text-gray-300 hover:text-white disabled:opacity-40 disabled:cursor-not-allowed'
const field = 'bg-black/30 border border-white/10 rounded px-1.5 py-0.5 text-gray-200'
const ACTIONS = ['continue', 'step', 'reject', 'stop']

/* One held request (wireframe card): who, how long, why, what the request is, and the four actions. A viewer without the
   manage privilege sees the actions disabled with the privilege named next to them; the proxy still decides. `result` is the
   text of the action just taken. Content (prompt text) is shown only when the API returned it. */
export function HeldCard({ item, busy, canManage, onAct, result, children }) {
  const raw = item.raw || {}
  return (
    <li className="rounded border border-white/10 p-2 space-y-1.5" data-testid="held">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5">
        <span className="text-gray-100 font-bold">{item.agent || raw.agent || 'agent'}</span>
        {children}
        <span className="text-gray-400">Held {item.age}</span>
        <span className="text-cyan-300" title={item.detail}>{item.reason}</span>
        <span className="text-gray-400">{item.size}</span>
        <span className="text-gray-400">{item.cost}</span>
        <span className={item.verdictTone === 'ok' ? 'text-gray-400' : 'text-amber-300'} title={item.rules.join(', ')}>guard {item.verdict}</span>
        {item.timeout ? <span className="text-gray-500">{item.timeout}</span> : null}
      </div>
      <div className="text-gray-400 break-words" data-testid="held-what">{heldWhat(raw)}</div>
      {item.content ? <pre className="whitespace-pre-wrap break-words text-gray-300 max-h-32 overflow-auto">{item.content}</pre> : null}
      {result ? <div className="text-emerald-300" role="status">{result}</div> : (
        <div className="flex flex-wrap items-center gap-1">
          {ACTIONS.map((a) => (
            <button key={a} type="button" disabled={busy || !canManage} aria-disabled={busy || !canManage} onClick={() => onAct(item.id, a)}
              title={canManage ? '' : `${ACTION_WORDS[a]} ${MANAGE_REASON}`} className={btn}>{ACTION_WORDS[a]}</button>
          ))}
          {!canManage ? <span className="text-[10px] text-gray-500">Actions: {MANAGE_REASON}</span> : null}
        </div>
      )}
    </li>
  )
}

export { ACTION_RESULT }

/* Breakpoint rows: scope words, when words, hits (not kept by the proxy: NoData), state, Disable/Enable and Remove. */
export function BreakpointRows({ list, busy, canManage, onRemove, onToggle, showScope = true, showHits = true, readOnly = false }) {
  if (!list.length) return <div className="text-gray-500">None set.</div>
  const why = readOnly ? 'The run is finished: set breakpoints for the next run on the Debug page' : canManage ? '' : `Changing breakpoints ${MANAGE_REASON}`
  return (
    <ul className="space-y-1" data-testid="breakpoint-rows">
      {list.map((b) => {
        const w = breakpointWords(b), st = breakpointState(b)
        return (
          <li key={b.id} className="flex flex-wrap items-center gap-x-3 gap-y-1" data-testid="breakpoint-row">
            {showScope ? <span className="text-gray-100">{w.scope}</span> : null}
            <span className="text-gray-300">{w.when}</span>
            {showHits ? <span className="text-gray-500">hits: <NoData id="dbg-breakpoint-hits" compact /></span> : null}
            <span className={st.tone === 'on' ? 'text-emerald-300' : 'text-gray-400'} data-testid="bp-state">{st.label}</span>
            <button type="button" disabled={busy || !canManage || readOnly} title={why} onClick={() => onToggle(b.id, st.tone !== 'on')} className={btn}>{st.tone === 'on' ? 'Disable' : 'Enable'}</button>
            <button type="button" disabled={busy || !canManage || readOnly} title={why} onClick={() => onRemove(b.id)} className={btn} aria-label={`Remove ${w.scope}: ${w.when}`}>Remove</button>
          </li>
        )
      })}
    </ul>
  )
}

/* Add-breakpoint form (wireframe): scope selector, trigger selector, value where one is needed, Add breakpoint. Choices the
   proxy cannot do (namespace scope, anomaly trigger) stay in the lists, disabled, with their reason in the option and below. */
export function BreakpointAdd({ inRun, runId, existingIds, busy, canManage, onAdd, readOnly = false }) {
  const [f, setF] = useState({ scope: 'all', scopeValue: '', trigger: 'tool_call', value: '', metric: BREAK_METRICS[0], op: '>=', customValue: '' })
  const [err, setErr] = useState('')
  const sc = SCOPE_CHOICES.find((s) => s.id === f.scope)
  const tr = TRIGGER_CHOICES.find((t) => t.id === f.trigger)
  const off = busy || !canManage || readOnly
  const why = readOnly ? 'The run is finished: set breakpoints for the next run on the Debug page' : canManage ? '' : `Adding breakpoints ${MANAGE_REASON}`
  const add = () => {
    const bp = buildBreakpointV2(f, existingIds, runId)
    if (bp.error) return setErr(bp.error)
    setErr('')
    onAdd(bp)
  }
  const disabledScope = scopeChoices(inRun).filter((s) => s.disabled)
  const disabledTrig = TRIGGER_CHOICES.filter((t) => t.disabled)
  return (
    <div className="space-y-1" data-testid="breakpoint-add">
      <div className="flex flex-wrap items-center gap-1">
        <select aria-label="Breakpoint scope" className={field} value={f.scope} disabled={off} onChange={(e) => setF({ ...f, scope: e.target.value })}>
          {scopeChoices(inRun).map((s) => <option key={s.id} value={s.id} disabled={s.disabled}>{s.label}{s.disabled ? ` (not available)` : ''}</option>)}
        </select>
        {sc && sc.needsValue ? <input aria-label="Scope value" className={`${field} w-36`} placeholder={sc.placeholder} disabled={off} value={f.scopeValue} onChange={(e) => setF({ ...f, scopeValue: e.target.value })} /> : null}
        <select aria-label="Breakpoint trigger" className={field} value={f.trigger} disabled={off} onChange={(e) => setF({ ...f, trigger: e.target.value })}>
          {TRIGGER_CHOICES.map((t) => <option key={t.id} value={t.id} disabled={t.disabled}>{t.label}{t.disabled ? ' (not available)' : ''}</option>)}
        </select>
        {tr && tr.needsValue ? <input aria-label="Trigger value" className={`${field} w-28`} placeholder={tr.placeholder} disabled={off} value={f.value} onChange={(e) => setF({ ...f, value: e.target.value })} /> : null}
        {tr && tr.custom ? (
          <>
            <select aria-label="Metric" className={field} disabled={off} value={f.metric} onChange={(e) => setF({ ...f, metric: e.target.value })}>{BREAK_METRICS.map((m) => <option key={m} value={m}>{m}</option>)}</select>
            <select aria-label="Operator" className={field} disabled={off} value={f.op} onChange={(e) => setF({ ...f, op: e.target.value })}>{BREAK_OPS.map((o) => <option key={o} value={o}>{o}</option>)}</select>
            <input aria-label="Value" className={`${field} w-24`} disabled={off} value={f.customValue} onChange={(e) => setF({ ...f, customValue: e.target.value })} />
          </>
        ) : null}
        <button type="button" disabled={off} title={why} onClick={add} className={btn}>Add breakpoint</button>
        {why ? <span className="text-[10px] text-gray-500">{why}</span> : null}
      </div>
      <div className="text-[10px] text-gray-500 space-y-0.5">
        {disabledScope.map((s) => <div key={s.id}>Scope "{s.label}": {s.reason}. <NoData id={s.capture} compact /></div>)}
        {disabledTrig.map((t) => <div key={t.id}>Trigger "{t.label}": {t.reason}. <NoData id={t.capture} compact /></div>)}
      </div>
      {err ? <Alert>{err}</Alert> : null}
    </div>
  )
}
