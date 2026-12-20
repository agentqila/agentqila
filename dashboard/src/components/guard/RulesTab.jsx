import React, { useEffect, useMemo, useState } from 'react'
import { askConfirm } from '../ds/askConfirm'
import { useStore } from '../../store'
import { arr, errText, fetchJson, sendJson, staleNote } from '../../runsShared'
import { loadRulesEngine } from '../../rulesWasm'
import { sortRuleRows, ruleRowSummary, ruleOnly, newRule, fromTemplate, isBuiltin } from '../../ruleBuilder'
import RuleEditor from './RuleEditor'
import RuleTransfer from './RuleTransfer'
import { useLocation } from 'react-router-dom'
import { paramRule } from '../../ds/guardStory'
import useTableFilter from '../ds/TableFilter'
import InfoTip from '../ds/InfoTip'
import { MiniChart, StatsPanel, StatsSummary, StatsSwitch, useRuleStats } from './RuleStats'
import { LimitNotes, LimitResetDialog, LimitRow, limitRuleIds, useGuardLimits } from './LimitRows'

const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'
const STATUS_TONE = { on: 'good', off: 'muted', error: 'bad', 'not running': 'warn' }

export default function RulesTab() {
  // a rule link (ds/entityLinks: /guard?rule=<id>) opens the rules filtered to it
  const { search: locSearch } = useLocation()
  const debounced = useStore((s) => s.debouncedEventCount)
  const [rules, setRules] = useState({ data: null, error: null })
  const [engine, setEngine] = useState(null)
  const [cat, setCat] = useState(null)
  const [templates, setTemplates] = useState([])
  const [editing, setEditing] = useState(null) // {rule, isNew, key}
  const [msg, setMsg] = useState({ text: '', error: false })
  const [tick, setTick] = useState(0)
  const [openId, setOpenId] = useState('')
  const [statsTick, setStatsTick] = useState(0)

  useEffect(() => {
    let dead = false
    fetchJson('/api/rules')
      .then((d) => { if (!dead) setRules({ data: d, error: null }) })
      .catch((e) => { if (!dead) setRules((c) => ({ data: c.data, error: errText(e) })) })
    return () => { dead = true }
  }, [debounced, tick])

  useEffect(() => {
    let dead = false
    loadRulesEngine().then(async (en) => {
      const [c, t] = await Promise.all([en.catalogue(), en.templates()])
      if (!dead) { setEngine(en); setCat(c); setTemplates(arr(t)) }
    }).catch((e) => { if (!dead) setMsg({ text: `The rule engine could not load: ${errText(e)}`, error: true }) })
    return () => { dead = true }
  }, [])

  const readOnly = !rules.data || !!rules.data.read_only
  const rows = useMemo(() => sortRuleRows(rules.data ? rules.data.rules : []), [rules.data])
  const ids = rows.map((r) => r.id)
  const stats = useRuleStats(ids, rules.data !== null, statsTick)
  // the run limits are the first rows of the list (their warn and block rules are drawn once, as the limit)
  const lim = useGuardLimits()
  const limitIds = useMemo(() => new Set(lim.rows.flatMap((r) => limitRuleIds(r.scope))), [lim.rows])
  const names = useMemo(() => Object.fromEntries(rows.map((r) => [r.id, r.name || r.id])), [rows])
  const charts = stats.status === 'ready'
  const tableRows = useMemo(() => rows.filter((r) => !limitIds.has(r.id)), [rows, limitIds])
  const f = useTableFilter(tableRows, ['id', 'name', 'description', (r) => { const s = ruleRowSummary(r); return [s.kind, s.status, s.mode, s.actions] }], { noun: 'rule', initial: paramRule(locSearch) })
  // the stored rules the draft is checked against: every other rule (a new draft is checked against all of them)
  const others = useMemo(
    () => rows.filter((r) => !editing || editing.isNew || r.id !== editing.rule.id).map(ruleOnly),
    [rows, editing],
  )
  const say = (text, error = false) => setMsg({ text, error })
  const open = (rule, isNew) => { setEditing({ rule, isNew, key: `${rule.id}:${Date.now()}` }); say('') }
  const saved = (text) => { setEditing(null); say(text); setTick((t) => t + 1) }
  const act = (p, okText) => p.then(() => { say(okText); setTick((t) => t + 1) }).catch((e) => say(errText(e), true))
  const remove = async (r) => {
    if (!(await askConfirm({ title: `Delete rule ${r.name || r.id}`, body: 'The proxy stops applying it within about 5 seconds.', confirmLabel: 'Delete rule', danger: true }))) return
    act(sendJson(`/api/rules/${encodeURIComponent(r.id)}`, 'DELETE'), `Deleted ${r.id}.`)
  }
  const reset = async (r) => {
    if (!(await askConfirm({ title: `Reset ${r.name || r.id}`, body: 'Your changes to this rule are replaced by its default.', confirmLabel: 'Reset to default', danger: true }))) return
    act(sendJson(`/api/rules/${encodeURIComponent(r.id)}/reset`, 'POST'), `${r.id} reset to its default.`)
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap gap-2 items-center text-xs font-mono">
        {readOnly || !engine ? null : (
          <>
            <button type="button" data-testid="new-rule" className={btn} onClick={() => open(newRule(ids), true)}>New rule</button>
            {templates.length ? (
              <select data-testid="new-rule-template" aria-label="start from a template" className="bg-black/30 border border-white/10 rounded px-1 py-0.5" value=""
                onChange={(e) => { const t = templates.find((x) => x.id === e.target.value); if (t) open(fromTemplate(t, ids), true) }}>
                <option value="">Start from a template…</option>
                {templates.map((t) => <option key={t.id} value={t.id}>{t.title}</option>)}
              </select>
            ) : null}
          </>
        )}
        {readOnly && rules.data ? <span className="text-gray-500">Read-only dashboard: rules are shown, not editable.</span> : null}
        <StatsSwitch onChanged={() => { setStatsTick((t) => t + 1); setOpenId('') }} />
        {rules.data ? <RuleTransfer engine={engine} rules={rows} readOnly={readOnly} onDone={(text, error) => { if (text) say(text, error); setTick((t) => t + 1) }} /> : null}
      </div>
      <LimitNotes lim={lim} />
      {msg.text ? <div data-testid="rules-message" className={`text-xs font-mono ${msg.error ? 'text-red-400' : 'text-cyan-300'}`}>{msg.text}</div> : null}
      {editing && engine && cat ? (
        <RuleEditor key={editing.key} engine={engine} cat={cat} initial={editing.rule} isNew={editing.isNew} readOnly={readOnly} others={others}
          onSaved={saved} onCancel={() => setEditing(null)} />
      ) : null}
      <div className="glass-card p-3 text-sm">
        {rules.data === null && !rules.error ? <div className="text-cyan-400 animate-pulse">Loading rules…</div> : null}
        {rules.data === null && rules.error ? <div className="text-red-400">Could not load: {rules.error}</div> : null}
        {rules.data !== null && rules.error ? <div className="text-gray-500 mb-1">{staleNote(rules.error)}</div> : null}
        {rows.length || lim.rows.length ? (
          <div className="space-y-2">
          {charts ? <StatsSummary stats={stats} names={names} /> : null}
          {f.bar}
          <table className="rules-table w-full text-sm" data-testid="rules-table">
            <thead><tr><th className="py-1 pr-3">Rule</th><th className="pr-3">Status</th><th className="pr-3">Actions</th><th className="pr-3 num">Last 7 days</th><th className="pr-3">Last fired</th><th /></tr></thead>
            <tbody>
              {lim.rows.map((r) => <LimitRow key={r.scope} lim={lim} r={r} stats={stats} charts={charts} openId={openId} setOpenId={setOpenId} />)}
              {f.shown.map((r) => {
                const s = ruleRowSummary(r)
                return (
                  <React.Fragment key={r.id}>
                  <tr data-testid={`rule-row-${r.id}`} className="align-top">
                    <td className="py-2 pr-3 rule-cell">
                      <div className="rule-name">{r.name || r.id}</div>
                      <div className="rule-sub">{s.kind} · {r.id}</div>
                      {r.description ? <div className="rule-desc"><span className="rule-clamp" title="">{r.description}</span><InfoTip label={`About ${r.name || r.id}`} align="left">{r.description}</InfoTip></div> : null}
                    </td>
                    <td className="pr-3"><span className={`rule-chip ${STATUS_TONE[s.status] || 'muted'}`}>{s.status}</span><div className="rule-sub">{s.mode}</div></td>
                    <td className="pr-3">{s.actions}</td>
                    <td className="pr-3 num" data-testid={`rule-counts-${r.id}`}>
                      {charts && stats.rules[r.id] ? <MiniChart ruleId={r.id} name={r.name || r.id} rule={stats.rules[r.id]} starts={stats.starts} open={openId === r.id} onOpen={() => setOpenId(openId === r.id ? '' : r.id)} /> : null}
                      <div className="rule-sub">{s.counts}</div>
                    </td>
                    <td className="pr-3">{s.last}</td>
                    <td className="whitespace-nowrap">
                      <button type="button" className={btn} disabled={!engine} onClick={() => open(ruleOnly(r), false)}>{readOnly ? 'View' : 'Edit'}</button>{' '}
                      {readOnly ? null : isBuiltin(r)
                        ? <button type="button" className={btn} onClick={() => reset(r)}>Default</button>
                        : <button type="button" className={btn} onClick={() => remove(r)}>Delete</button>}
                    </td>
                  </tr>
                  {charts && openId === r.id && stats.rules[r.id] ? (
                    <tr data-testid={`rule-stats-row-${r.id}`}><td colSpan={6} className="rs-cell"><StatsPanel ruleId={r.id} name={r.name || r.id} rule={stats.rules[r.id]} starts={stats.starts} /></td></tr>
                  ) : null}
                  </React.Fragment>
                )
              })}
            </tbody>
          </table>
          </div>
        ) : null}
      </div>
      <LimitResetDialog lim={lim} />
    </div>
  )
}
