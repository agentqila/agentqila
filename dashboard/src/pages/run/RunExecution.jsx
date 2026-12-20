import React, { useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import PageStory from '../../components/ds/PageStory'
import InfoTip from '../../components/ds/InfoTip'
import PageFrame from '../../components/ds/PageFrame'
import EntityLink from '../../components/ds/EntityLink'
import { Pill } from '../../components/ds/Wf'
import useLoad from '../../components/ds/useLoad'
import { fetchJson, isUuid } from '../../runsShared'
import { entityRoute } from '../../ds/entityLinks'
import * as ev from '../../ds/execView'

const EXEC_EMPTY = 'No execution was recorded for this run. Runs report steps once the agent is instrumented.'
const CARD = 'glass-card p-4'
const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'
const SELECT = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs font-mono text-gray-200 max-w-full'
const FILTER_LABELS = { type: 'Type', status: 'Status', retries: 'Retries', approval: 'Approval' }

function Select({ id, label, value, options, onChange }) {
  return (
    <label className="cc-text-meta font-mono text-gray-400 flex flex-col gap-1" htmlFor={id}>{label}
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)} className={SELECT} data-testid={id}>
        {options.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
      </select>
    </label>
  )
}

function Detail({ node, nodes, onClose }) {
  const d = ev.nodeDetail(node, nodes)
  return (
    <section className={CARD} data-testid="exec-detail" aria-label={`Detail of ${d.title}`}>
      <div className="flex items-start justify-between gap-2">
        <h2 className={H}>{d.type}: {d.title}</h2>
        <button type="button" onClick={onClose} className="cc-text-meta font-mono text-cyan-300 hover:underline" data-testid="exec-detail-close">Close</button>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2 text-xs font-mono">
        <Pill tone={d.tone}>{node.type === 'approval' ? d.approval : d.status}</Pill>
        {d.structural ? <Pill tone="info">structure</Pill> : null}
        <span className="text-gray-500">{d.basis}</span>
      </div>
      {d.recovery ? <div className="mt-2 text-xs font-mono text-amber-300" data-testid="exec-recovery">{d.recovery}</div> : null}
      {d.structuralNote ? <div className="mt-2 cc-text-meta font-mono text-gray-400">{d.structuralNote}</div> : null}
      <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-xs font-mono">
        <dt className="text-gray-500">Own usage</dt><dd className="text-gray-200">{d.own}</dd>
        <dt className="text-gray-500">With children</dt><dd className="text-gray-200">{d.rollup}</dd>
        <dt className="text-gray-500">Cost basis</dt><dd className="text-gray-200">{d.costBasis}</dd>
        <dt className="text-gray-500">Children</dt><dd className="text-gray-200">{d.childCount}</dd>
      </dl>
      {d.attempts.length ? (
        <ul className="mt-2 space-y-1 text-xs font-mono" data-testid="exec-attempts">
          {d.attempts.map((a, i) => (
            <li key={i} className={a.failed ? 'text-red-300' : 'text-gray-300'}>
              {a.failed ? <span className="font-bold">Failed: </span> : null}{a.text}{a.op_id ? <span className="text-gray-500">{` · op ${a.op_id}`}</span> : null}
            </li>
          ))}
        </ul>
      ) : <div className="mt-2 text-xs font-mono text-gray-500">No attempts recorded for this step.</div>}
      {node.type === 'tool' && node.label ? <div className="mt-2 cc-text-meta font-mono"><EntityLink kind="tool" id={node.label}>Tool policy and decisions for {node.label} →</EntityLink></div> : null}
    </section>
  )
}

function TreeRow({ t, open, selected, onSelect, onToggle, match }) {
  const n = t.node
  const rec = ev.recoveryText(n)
  const label = n.type === 'approval' ? ev.approvalText(n) : ev.nodeStatusText(n)
  return (
    <li role="treeitem" aria-level={t.depth + 1} aria-expanded={t.children.length ? open : undefined} aria-selected={selected}
      className={match ? '' : 'opacity-50'} data-testid="exec-node" data-exec-type={n.type} data-status={n.status}>
      <div className="flex flex-wrap items-center gap-2 py-1" style={{ paddingLeft: t.depth * 16 }}>
        {t.children.length
          ? <button type="button" onClick={() => onToggle(n.exec_id)} aria-label={`${open ? 'Collapse' : 'Expand'} ${n.label || n.exec_id}`} className="text-gray-400 w-4 text-xs font-mono">{open ? '-' : '+'}</button>
          : <span className="w-4" aria-hidden="true" />}
        <button type="button" onClick={() => onSelect(n.exec_id)} className={`text-left text-xs font-mono hover:underline ${selected ? 'text-white font-bold' : 'text-gray-200'}`}>
          <span className="text-gray-500">{ev.typeLabel(n.type)}</span> {n.label || n.exec_id}
        </button>
        <Pill tone={n.type === 'approval' ? ev.approvalTone(n) : ev.nodeStatusTone(n)}>{label}</Pill>
        {rec ? <Pill tone="warn" title={rec}>{n.recovered_failure ? 'recovered after failure' : rec}</Pill> : null}
        {t.root_reason === 'missing_parent' ? <Pill tone="warn" dashed title="Its parent was never recorded">parent missing</Pill> : null}
        {t.root_reason === 'cycle' ? <Pill tone="warn" dashed title="The parent chain loops; it was cut here">parent cycle cut</Pill> : null}
        <span className="cc-text-meta font-mono text-gray-500">{ev.costText(n.rollup_usage, n.cost_basis)}</span>
      </div>
      {t.children.length && open ? (
        <ul role="group">
          {t.children.map((c) => <TreeRow key={c.node.exec_id} t={c} open={!onToggle.collapsed.has(c.node.exec_id)} selected={onSelect.id === c.node.exec_id} onSelect={onSelect} onToggle={onToggle} match={match} />)}
        </ul>
      ) : null}
    </li>
  )
}

/* One run's execution tree (/runs/:runId/execution): workflow, teams, agents, model calls, tools and approvals, each with
   its attempts, retries and recovered failures, plus a timeline and filters. The words come from ds/execView.js. */
export default function RunExecution() {
  const { runId } = useParams()
  const valid = isUuid(runId)
  const [filters, setFilters] = useState(ev.EMPTY_FILTERS)
  const [sort, setSort] = useState('order')
  const [sel, setSel] = useState('')
  const [collapsed, setCollapsed] = useState(() => new Set())
  const q = ev.filterQuery(filters)
  const [res] = useLoad(() => (valid ? fetchJson(`/api/runs/${encodeURIComponent(runId)}/execution${q}`) : Promise.resolve(null)), [runId, q], { soft: null })
  const data = res.data
  const nodes = useMemo(() => (data && Array.isArray(data.nodes) ? data.nodes : []), [data])
  const view = useMemo(() => ev.filterNodes(nodes, filters), [nodes, filters])
  const forest = useMemo(() => ev.buildTree(view.nodes, { sort }), [view, sort])
  const rows = useMemo(() => ev.flatten(forest, collapsed), [forest, collapsed])
  const timeline = useMemo(() => ev.timelineRows(forest), [forest])
  const tools = useMemo(() => ev.toolNames(nodes), [nodes])
  const cov = ev.coverageInfo(data && data.coverage)
  const selected = nodes.find((x) => x.exec_id === sel) || null
  const toggle = (id) => setCollapsed((s) => { const c = new Set(s); if (c.has(id)) c.delete(id); else c.add(id); return c })
  toggle.collapsed = collapsed
  const select = (id) => setSel(id)
  select.id = sel
  const setF = (k) => (v) => setFilters((f) => ({ ...f, [k]: v }))
  if (!valid) return <div className="text-xs text-red-400 font-mono">invalid run id</div>
  const tree = forest.map((t) => <TreeRow key={t.node.exec_id} t={t} open={!collapsed.has(t.node.exec_id)} selected={sel === t.node.exec_id} onSelect={select} onToggle={toggle} match={view.match.has(t.node.exec_id)} />)
  return (
    <PageFrame testid="run-execution-page" heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">Run execution
          <InfoTip label="What the execution tree is">Every step this run took, grouped by who ran it: workflow, teams (structure), agents, model calls, tool calls and approvals. Retries and recovered failures stay visible even when the step finally succeeded.</InfoTip>
        </h1>}>
      <div className="max-w-6xl space-y-4">
      <div className="cc-text-meta font-mono text-gray-500">
        <Link to="/runs" className="hover:text-cyan-300">Runs</Link>{' · '}
        <Link to={entityRoute('run', runId)} className="hover:text-cyan-300" title={runId}>run {runId.slice(0, 8)}</Link>{' · Execution'}
      </div>

      {ev.isProxyView(data) ? <div className={`${CARD} text-xs font-mono text-amber-300`} role="note" data-testid="exec-proxy-banner">{ev.proxyBanner(data)}</div> : null}

      <PageStory data={data} story={ev.execStory} loading={res.loading} error={res.error} noData={EXEC_EMPTY}>
        {data ? <span data-testid="exec-coverage" data-complete={cov.complete ? 'yes' : 'no'}><Pill tone={cov.tone}>{cov.complete ? 'Complete' : 'Partial'}</Pill> <span className="text-gray-400">{cov.text}</span></span> : null}
        {data && data.page && data.page.next ? <span className="text-amber-300">More steps exist than are shown on this page.</span> : null}
      </PageStory>

      <section className={CARD} aria-label="Filters">
        <div className="flex flex-wrap items-end gap-3">
          {['type', 'status', 'retries', 'approval'].map((k) => <Select key={k} id={`exec-filter-${k}`} label={FILTER_LABELS[k]} value={filters[k]} options={ev.FILTER_OPTIONS[k]} onChange={setF(k)} />)}
          <Select id="exec-filter-tool" label="Tool" value={filters.tool} options={[['', 'Any tool'], ...tools.map((t) => [t, t]), ...(filters.tool && !tools.includes(filters.tool) ? [[filters.tool, filters.tool]] : [])]} onChange={setF('tool')} />
          <Select id="exec-sort" label="Order" value={sort} options={ev.SORT_OPTIONS} onChange={setSort} />
          {ev.filtersActive(filters) ? <button type="button" onClick={() => setFilters(ev.EMPTY_FILTERS)} className="cc-text-meta font-mono text-cyan-300 hover:underline" data-testid="exec-filter-clear">Clear filters</button> : null}
        </div>
      </section>

      <div className="grid gap-4 lg:grid-cols-2">
        <section className={CARD} data-testid="exec-tree" aria-label="Execution tree">
          <h2 className={H}>Tree</h2>
          {rows.length ? <ul role="tree" className="mt-2">{tree}</ul>
            : <div className="mt-2 text-xs font-mono text-gray-500">{res.loading ? 'Loading...' : ev.filtersActive(filters) ? 'No step matches these filters.' : 'No steps recorded.'}</div>}
        </section>
        <section className={CARD} data-testid="exec-timeline" aria-label="Attempt timeline">
          <h2 className={H}>Timeline <span className="text-gray-500 normal-case">one row per attempt, bars scaled to the longest</span></h2>
          {timeline.length ? (
            <ol className="mt-2 space-y-1">
              {timeline.map((r) => (
                <li key={r.key} className="cc-text-meta font-mono" data-testid="exec-timeline-row" data-failed={r.failed ? 'yes' : 'no'}>
                  <button type="button" onClick={() => setSel(r.exec_id)} className="text-left hover:underline text-gray-200" style={{ paddingLeft: r.depth * 8 }}>
                    {r.label}: <span className={r.failed ? 'text-red-300' : 'text-gray-400'}>{r.text}</span>
                  </button>
                  <div className="h-1.5 bg-white/5 rounded mt-0.5" aria-hidden="true"><div className={`h-1.5 rounded ${r.failed ? 'bg-red-400/70' : r.retry ? 'bg-amber-400/70' : 'bg-cyan-400/60'}`} style={{ width: `${r.pct}%` }} /></div>
                </li>
              ))}
            </ol>
          ) : <div className="mt-2 text-xs font-mono text-gray-500">Nothing to show.</div>}
        </section>
      </div>

      {selected ? <Detail node={selected} nodes={nodes} onClose={() => setSel('')} /> : null}
      </div>
    </PageFrame>
  )
}
