import React, { useRef, useState } from 'react'
import useLoad from '../ds/useLoad'
import EmptyState from '../ds/EmptyState'
import { useWsTo } from '../ds/useHubBase'
import { jget, jsend, useJudgeSchema } from './judgesApi'
import { BTN, ErrorList, Field, INPUT, LoadState, PageShell, Select, Td, Th } from './JudgesShared'
import {
  PAGE_SIZE, canRetry, canWrite, errorLines, executionsUrl, fmtUsd, optionsFrom, pageInfo, ruleSpendLine, spendStrip, stateText,
} from './judgesLogic'

// Judge execution log: one row per judge attempt (ids, codes, tokens, cost; never text), a spend strip over it, filters, paging,
// CSV export and a retry for failed rule executions. Spend, caps and the kill switch are Rust's: this page only shows them.

export function SpendStrip({ spend }) {
  if (!spend) return null
  const tiles = spendStrip(spend)
  return (
    <section className="space-y-2" data-testid="judge-spend-strip" aria-label="Judge spend">
      <ul className="grid grid-cols-2 gap-2 md:grid-cols-4">
        {tiles.map((t) => (
          <li key={t.id} className="glass-card p-2" data-testid={`spend-${t.id}`}>
            <div className="cc-text-meta uppercase font-mono text-gray-500">{t.label}</div>
            <div className="text-sm text-gray-100 font-mono">{t.value}</div>
          </li>))}
      </ul>
      <div className="grid gap-3 md:grid-cols-2">
        <div data-testid="spend-rules">
          <h4 className="text-xs font-semibold text-gray-200">Rules today, spend of cap</h4>
          {(spend.rules || []).length ? <ul className="text-xs text-gray-300 list-disc pl-4">{spend.rules.map((r) => <li key={r.rule_id}>{ruleSpendLine(r)}</li>)}</ul> : <p className="text-xs text-gray-500">No rules.</p>}
        </div>
        <div data-testid="spend-events">
          <h4 className="text-xs font-semibold text-gray-200">Recent cap events</h4>
          {(spend.cap_events || []).length
            ? <ul className="text-xs text-gray-300 list-disc pl-4">{spend.cap_events.map((e, i) => <li key={i}>{String(e.at).slice(0, 16).replace('T', ' ')} {e.code}{e.rule_id ? ` (${e.rule_id})` : ''}: {fmtUsd(e.spent_usd)} of {fmtUsd(e.cap_usd)}</li>)}</ul>
            : <p className="text-xs text-gray-500">None.</p>}
        </div>
      </div>
    </section>
  )
}

export function LogFilters({ schema, filters, onChange, judges, rules }) {
  const o = optionsFrom(schema)
  const set = (k) => (v) => onChange({ ...filters, [k]: v })
  return (
    <div className="flex flex-wrap items-end gap-3" data-testid="log-filters">
      <Field label="State" htmlFor="log-state"><Select id="log-state" value={filters.state} rows={o.executionStates} blank="any state" onChange={set('state')} /></Field>
      <Field label="Judge" htmlFor="log-judge"><Select id="log-judge" value={filters.judge} rows={judges.map((j) => ({ value: j.judge_id, label: j.name }))} blank="any judge" onChange={set('judge')} /></Field>
      <Field label="Rule" htmlFor="log-rule"><Select id="log-rule" value={filters.rule} rows={rules.map((r) => ({ value: r.rule_id, label: r.name }))} blank="any rule" onChange={set('rule')} /></Field>
      <Field label="Agent" htmlFor="log-agent"><input id="log-agent" className={`${INPUT} w-40`} value={filters.agent} placeholder="agent name" onChange={(e) => set('agent')(e.target.value)} /></Field>
    </div>
  )
}

export function JudgeLogView({ schema, spend, data, filters, onFilters, offset, onOffset, judges, rules, onRetryRow, rowErrors = [], emptyAction }) {
  const rows = (data && data.executions) || []
  const pg = pageInfo(data && data.total, data && data.limit, offset)
  const judgeName = (id) => (judges.find((j) => j.judge_id === id) || {}).name || id
  const ruleName = (id) => (rules.find((r) => r.rule_id === id) || {}).name || id
  const filtered = !!(filters.state || filters.judge || filters.rule || filters.agent)
  return (
    <div className="space-y-4">
      <SpendStrip spend={spend} />
      <LogFilters schema={schema} filters={filters} onChange={(f) => { onFilters(f); onOffset(0) }} judges={judges} rules={rules} />
      <ErrorList lines={rowErrors} />
      {!rows.length ? (
        <EmptyState testid="log-empty" title={filtered ? 'No executions match these filters' : 'No judge executions yet'}
          body={filtered ? 'Clear a filter to see more.' : 'Every judge attempt, from a rule, a test or a collection apply, is listed here with its cost.'}
          action={filtered ? { label: 'Clear filters', onClick: () => { onFilters({ state: '', judge: '', rule: '', agent: '' }); onOffset(0) } } : emptyAction} />
      ) : (
        <>
          <div className="flex items-center justify-between text-xs text-gray-400">
            <span data-testid="log-count">{pg.from} to {pg.to} of {pg.total}</span>
            <a className="text-cyan-300 hover:underline font-mono" href={executionsUrl({ ...filters, limit: 200, offset: 0, format: 'csv' })} data-testid="log-csv" download>Export CSV</a>
          </div>
          <table className="w-full" data-testid="log-table">
            <thead><tr><Th>Time</Th><Th>Run</Th><Th>Judge</Th><Th>Rule</Th><Th>State</Th><Th>Tokens in / out</Th><Th>Cost</Th><Th>Latency</Th><Th><span className="sr-only">Retry</span></Th></tr></thead>
            <tbody>{rows.map((r) => (
              <tr key={r.execution_id} className="border-t border-cc-border" data-testid="log-row">
                <Td>{String(r.created_at || '').slice(0, 19).replace('T', ' ')}</Td>
                <Td><code>{r.run_id || r.trigger}</code></Td>
                <Td>{`${judgeName(r.judge_id)}@v${r.judge_version}`}</Td>
                <Td>{r.rule_id ? ruleName(r.rule_id) : <span className="text-gray-500">{r.trigger}</span>}</Td>
                <Td className={r.state === 'failed' || r.state === 'dead' ? 'text-red-300' : 'text-gray-300'}>{stateText(r)}{r.attempts > 1 ? ` (${r.attempts} tries)` : ''}</Td>
                <Td>{`${r.tokens_in ?? 0} / ${r.tokens_out ?? 0}`}</Td><Td>{fmtUsd(r.cost_usd)}</Td><Td>{r.latency_ms == null ? '' : `${r.latency_ms} ms`}</Td>
                <Td>{canRetry(r, schema) ? <button type="button" className={BTN} onClick={() => onRetryRow(r)} data-testid="log-retry-row">Retry</button> : null}</Td>
              </tr>))}</tbody>
          </table>
          <div className="flex gap-2">
            <button type="button" className={BTN} disabled={pg.prev == null} onClick={() => onOffset(pg.prev)}>Previous</button>
            <button type="button" className={BTN} disabled={pg.next == null} onClick={() => onOffset(pg.next)}>Next</button>
          </div>
        </>
      )}
    </div>
  )
}

const NO_FILTERS = { state: '', judge: '', rule: '', agent: '' }

export default function JudgeLogPage() {
  const ws = useWsTo()
  const [sq, reloadSchema] = useJudgeSchema()
  const [filters, setFilters] = useState(NO_FILTERS)
  const [offset, setOffset] = useState(0)
  const [rowErrors, setRowErrors] = useState([])
  const [eq, reloadExec] = useLoad(() => jget(executionsUrl({ ...filters, limit: PAGE_SIZE, offset })), [filters.state, filters.judge, filters.rule, filters.agent, offset])
  const [spq, reloadSpend] = useLoad(() => jget('/api/judge-spend'), [])
  const [jq, reloadJudges] = useLoad(() => jget('/api/judges'), [])
  const [rq, reloadRules] = useLoad(() => jget('/api/judge-rules'), [])
  // a new filter or page keeps the last rows on screen while the next ones load (the filters must not unmount while typing)
  const last = useRef(null)
  if (eq.data) last.current = eq.data
  const rows = eq.data || last.current
  const q = { loading: sq.loading || (eq.loading && !rows) || spq.loading || jq.loading || rq.loading, error: sq.error || eq.error || spq.error || jq.error || rq.error }
  const retry = () => { reloadSchema(); reloadExec(); reloadSpend(); reloadJudges(); reloadRules() }
  const retryRow = async (r) => {
    setRowErrors([])
    const res = await jsend('POST', `/api/judge-executions/${r.execution_id}/retry`)
    if (res.ok) { reloadExec(); reloadSpend() } else setRowErrors(errorLines(res.data))
  }
  return (
    <PageShell title="Judge execution log" intro="Every judge attempt with its state and cost. No question or answer text is ever shown here." schema={sq.data} testid="judge-log-page">
      <LoadState q={q} onRetry={retry}>
        {sq.data && rows && spq.data ? (
          <JudgeLogView schema={sq.data} spend={spq.data} data={rows} filters={filters} onFilters={setFilters} offset={offset} onOffset={setOffset}
            judges={(jq.data && jq.data.judges) || []} rules={(rq.data && rq.data.rules) || []} onRetryRow={retryRow} rowErrors={rowErrors}
            emptyAction={canWrite(sq.data) ? { label: 'Create a rule', to: ws('/quality/rules') } : null} />
        ) : null}
      </LoadState>
    </PageShell>
  )
}
