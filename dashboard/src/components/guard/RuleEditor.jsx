import React, { useEffect, useState } from 'react'
import { askConfirm } from '../ds/askConfirm'
import { arr, errText, postJson } from '../../runsShared'
import { ruleOnly, isBuiltin, isModerationRule, normalizeWhen, errorsByField, enforceConfirm, builtinThreshold, setBuiltinThreshold, saveRule,
  REPEAT_MODES, repeatOf, setRepeat, stepAmount, repeatProbe, fitRepeat, repeatEditable, repeatSummary } from '../../ruleBuilder'
import ConditionGroup from './ConditionGroup'
import ActionForm from './ActionForm'
import { RuleFiringStrip } from './AnalyticsTab'

const field = 'bg-black/30 border border-white/10 rounded px-1 py-0.5 disabled:opacity-50'
const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'
const CHECK_DELAY_MS = 150
const NO_RULES = []
const list = (text) => String(text).split(',').map((s) => s.trim()).filter(Boolean)

/* `others`: the other stored rules. The draft is validated together with them (as the server will on save), so an id
   that is already taken is refused — POST /api/rules would otherwise create-or-replace silently. Errors that belong
   to other rules are not this draft's to fix, so only the draft's own are shown. */
export default function RuleEditor({ engine, cat, initial, isNew, readOnly, others = NO_RULES, onSaved, onCancel }) {
  const builtin = isBuiltin(initial)
  const moderation = isModerationRule(initial)
  const [rule, setRule] = useState(() => (builtin ? ruleOnly(initial) : { ...ruleOnly(initial), when: normalizeWhen(initial.when) }))
  const [check, setCheck] = useState({ checked: false, ok: false, errors: [], text: '' })
  const [preview, setPreview] = useState('')
  const [busy, setBusy] = useState(false)
  const [repeatView, setRepeatView] = useState(null)  // the engine's view of the repeat (applies, watched metric)
  const [repeatTouched, setRepeatTouched] = useState(false)  // the user chose the repeat: never changed for them

  useEffect(() => {
    let dead = false
    const id = setTimeout(async () => {
      try {
        const r = ruleOnly(rule)
        const [v, d, rv] = await Promise.all([engine.validate([...arr(others).map(ruleOnly), r]), engine.describe(r),
          engine.repeatView ? engine.repeatView(repeatProbe(r), 0) : null])
        if (dead) return
        if (rv) setRepeatView(rv)
        const fitted = fitRepeat(rule, rv, repeatTouched)
        if (fitted !== rule) { setRule(fitted); return }
        const mine = arr(v.errors).filter((e) => !e.rule_id || e.rule_id === r.id)
        setCheck({ checked: true, ok: !mine.length, errors: mine, text: d.text })
      } catch (e) {
        if (!dead) setCheck({ checked: true, ok: false, errors: [{ rule_id: rule.id, field: '', message: `could not check: ${errText(e)}` }], text: '' })
      }
    }, CHECK_DELAY_MS)
    return () => { dead = true; clearTimeout(id) }
  }, [rule, engine, others, repeatTouched])

  const byField = errorsByField(check.errors)
  const set = (patch) => setRule((r) => ({ ...r, ...patch }))
  const filters = rule.filters || {}
  const setFilter = (k, text) => set({ filters: { ...filters, [k]: list(text) } })

  const save = async () => {
    const ask = enforceConfirm(cat, rule, isNew ? null : ruleOnly(initial))
    if (ask && !(await askConfirm({ title: 'Save this rule?', body: ask, confirmLabel: 'Save rule' }))) return
    setBusy(true)
    const res = await saveRule(rule)
    setBusy(false)
    if (res.ok) onSaved(`Saved ${rule.name || rule.id} (version ${res.version}). The proxy picks it up within ~5 s.`)
    else setCheck((c) => ({ ...c, ok: false, errors: res.errors.length ? res.errors : [{ rule_id: rule.id, field: '', message: res.error }] }))
  }
  const runPreview = async () => {
    setPreview('Replaying the last 7 days…')
    try {
      const p = await postJson('/api/rules/preview', ruleOnly(rule))
      setPreview(`Would have fired ${p.would_fire_count} times in ${p.sessions} sessions over the last ${p.window_days} days${p.truncated ? ' (partial: the window was cut short)' : ''}.`)
    } catch (e) {
      setPreview(`Preview failed: ${errText(e)}`)
    }
  }

  const rp = repeatOf(rule, cat)
  const applies = repeatView ? repeatView.applies !== false : true
  const pick = (mode, step) => { setRepeatTouched(true); setRule((r) => setRepeat(r, mode, step)) }
  const repeatRow = repeatEditable(rule) ? (
    <div data-testid="repeat-control" className="flex flex-wrap gap-2 items-center text-gray-400">
      <label>repeat <select aria-label="repeat" className={field} value={rp.mode} disabled={!applies}
        onChange={(e) => pick(e.target.value, rp.step)}>
        {REPEAT_MODES.map((m) => <option key={m.mode} value={m.mode}>{m.label}</option>)}
      </select></label>
      {rp.mode === 'crossing' ? (
        <>
          <label>step <select aria-label="repeat step" className={field} value={rp.step === 'double' ? 'double' : 'add'} disabled={!applies}
            onChange={(e) => pick('crossing', e.target.value === 'double' ? 'double' : `+${stepAmount(rp.step) || '10'}`)}>
            <option value="double">double (2×, 4×, 8×)</option><option value="add">+ amount</option>
          </select></label>
          {rp.step !== 'double' ? (
            <label>+ <input aria-label="repeat amount" className={`${field} w-16`} value={stepAmount(rp.step)} disabled={!applies}
              onChange={(e) => pick('crossing', `+${e.target.value.trim()}`)} /></label>
          ) : null}
        </>
      ) : null}
      <span data-testid="repeat-note" className="text-gray-500">
        {applies ? repeatSummary(rp) : 'does not apply: blocks, stops, request changes and throttles act on every match'}
      </span>
    </div>
  ) : null

  return (
    <div data-testid="rule-editor" className="glass-card p-3 text-xs font-mono space-y-2">
      {!isNew && rule.id ? <RuleFiringStrip ruleId={rule.id} /> : null}
      <fieldset disabled={readOnly || busy} className="space-y-2">
        <div className="flex flex-wrap gap-2 items-center">
          <label>id <input aria-label="id" className={`${field} w-48`} value={rule.id} disabled={!isNew} onChange={(e) => set({ id: e.target.value })} /></label>
          <label>name <input aria-label="name" className={`${field} w-64`} value={rule.name || ''} disabled={builtin} onChange={(e) => set({ name: e.target.value })} /></label>
          <label><input type="checkbox" aria-label="enabled" checked={rule.enabled !== false} onChange={(e) => set({ enabled: e.target.checked })} /> on</label>
          {builtin ? null : (
            <>
              <label>mode <select data-testid="mode-select" aria-label="mode" className={field} value={rule.mode || 'enforce'} onChange={(e) => set({ mode: e.target.value })}>
                <option value="shadow">shadow (record only)</option><option value="enforce">enforce</option>
              </select></label>
              <label>when <select aria-label="trigger" className={field} value={rule.on} onChange={(e) => set({ on: e.target.value })}>
                {arr(cat.triggers).map((t) => <option key={t} value={t}>{t}</option>)}
              </select></label>
              <label>per <select aria-label="scope" className={field} value={rule.scope || 'session'} onChange={(e) => set({ scope: e.target.value })}>
                {arr(cat.scopes).map((s) => <option key={s} value={s}>{s}</option>)}
              </select></label>
            </>
          )}
          {moderation ? (
            <label>mode <select data-testid="mode-select" aria-label="mode" className={field} value={rule.mode || 'enforce'} onChange={(e) => set({ mode: e.target.value })}>
              <option value="shadow">shadow (record only)</option><option value="enforce">enforce</option>
            </select></label>
          ) : null}
        </div>
        {moderation ? (
          <>
            <div className="text-gray-400">If this category matches (the condition is fixed). Applies to the request and the reply.</div>
            <div><div className="text-gray-400 mb-1">Then (warn, redact or block first; then notify, tag or audit)</div><ActionForm rule={rule} setRule={setRule} cat={cat} byField={byField} /></div>
          </>
        ) : builtin ? (
          <>
            <label className="block">threshold (empty = off) <input aria-label="threshold" className={`${field} w-24`} value={builtinThreshold(rule)} onChange={(e) => setRule((r) => setBuiltinThreshold(r, e.target.value))} /></label>
            {repeatRow}
          </>
        ) : (
          <>
            <div className="flex flex-wrap gap-2 text-gray-400">
              {['client', 'model', 'subagent_type'].map((k) => (
                <label key={k}>{k} <input aria-label={`filter ${k}`} className={`${field} w-40`} placeholder="any" value={arr(filters[k]).join(', ')} onChange={(e) => setFilter(k, e.target.value)} /></label>
              ))}
            </div>
            <div><div className="text-gray-400 mb-1">If</div><ConditionGroup node={rule.when} path={[]} ctx={{ cat, trigger: rule.on, when: rule.when, setWhen: (w) => set({ when: w }), byField, negated: false }} /></div>
            <div><div className="text-gray-400 mb-1">Then</div><ActionForm rule={rule} setRule={setRule} cat={cat} byField={byField} /></div>
            <div className="flex flex-wrap gap-2 items-center text-gray-400">
              <label>cooldown s <input aria-label="cooldown" className={`${field} w-20`} value={rule.cooldown_s ?? 0} onChange={(e) => set({ cooldown_s: /^\d+$/.test(e.target.value) ? Number(e.target.value) : e.target.value })} /></label>
              <label><input type="checkbox" aria-label="once" checked={!!rule.once} onChange={(e) => set({ once: e.target.checked })} /> once per {rule.scope || 'session'}</label>
              <label>priority <input aria-label="priority" className={`${field} w-16`} value={rule.priority ?? 100} onChange={(e) => set({ priority: /^-?\d+$/.test(e.target.value) ? Number(e.target.value) : e.target.value })} /></label>
            </div>
            {repeatRow}
          </>
        )}
      </fieldset>
      <div data-testid="validation-source" className="text-[10px] text-gray-500">
        {engine.source === 'browser' ? 'checked in your browser' : `checked on the server (WebAssembly unavailable${engine.fallbackReason ? `: ${engine.fallbackReason}` : ''})`}
      </div>
      <div data-testid="rule-summary" className="text-cyan-200">{check.text}</div>
      {check.errors.length ? (
        <ul data-testid="rule-errors" className="text-red-400 space-y-0.5">
          {check.errors.map((e, i) => <li key={i}>{e.field ? `${e.field}: ` : ''}{e.message}</li>)}
        </ul>
      ) : null}
      {preview ? <div data-testid="rule-preview" className="text-gray-300">{preview}</div> : null}
      <div className="flex gap-2">
        {moderation ? null : <button type="button" className={btn} onClick={runPreview} disabled={!check.ok}>Preview last 7 days</button>}
        {readOnly ? null : <button type="button" data-testid="save-rule" className={btn} onClick={save} disabled={busy || !check.checked || !check.ok}>Save</button>}
        <button type="button" className={btn} onClick={onCancel}>Close</button>
      </div>
    </div>
  )
}
