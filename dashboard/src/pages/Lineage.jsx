import { useEffect, useMemo, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useSearchParams } from 'react-router-dom'
import LoadingSkeleton from '../components/LoadingSkeleton'
import Guide from '../components/ds/Guide'
import NoData from '../components/ds/NoData'
import ConfirmDialog from '../components/ds/ConfirmDialog'
import Collapsible from '../components/ds/Collapsible'
import InfoTip from '../components/ds/InfoTip'
import { useStore } from '../store'
import { noDataText } from '../ds/capture/registry'
import { usePlannedShown } from '../ds/capture/usePlanned'
import { fetchJson, errText, isUuid, runTabUrl, arr } from '../runsShared'
import ScopeBar from '../components/ds/ScopeBar'
import { runScope, overallScope, parseScope, supports, scopeParams, scopeUrl, NOT_AVAILABLE, topologyUrl, isRunScoped } from '../ds/scope'
import {
  HANDLING, HANDLING_LIST, nodeClasses, savingsPct, filterNodes, kindsOf, flowModel, edgeText, kpiTiles, sourceKind, isImportant, importantNodes, truncationNote, listSummary,
} from '../ds/lineageView'
import EntityLink from '../components/ds/EntityLink'
import { useWsTo } from '../components/ds/useHubBase'
import Alert from '../components/ds/Alert'

const TRANSFORM_COLORS = {
  compressed:    'bg-blue-500/10 text-blue-400 border-blue-500/30',
  pii_detected:  'bg-yellow-500/10 text-yellow-400 border-yellow-500/30',
  redacted:      'bg-purple-500/10 text-purple-300 border-purple-500/30',
  blocked:       'bg-red-500/10 text-red-400 border-red-500/30',
  deduped:       'bg-purple-500/10 text-purple-400 border-purple-500/30',
}
// No endpoint blocks a source for a namespace yet (capture item lineage.block_source); when one exists this becomes an async function(source).
const BLOCK_SOURCE = null

function TransformBadge({ name }) {
  const cls = TRANSFORM_COLORS[name] || 'bg-gray-500/10 text-gray-400 border-gray-500/30'
  return <span className={`px-2 py-0.5 text-xs rounded-full border ${cls}`}>{name}</span>
}

function StatCard({ label, value, sub }) {
  return (
    <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
      <div className="text-xs text-gray-500 mb-1">{label}</div>
      <div className="text-xl font-bold text-gray-200">{value}</div>
      {sub && <div className="text-xs text-gray-500 mt-1">{sub}</div>}
    </div>
  )
}

const SRC_X = 10; const SRC_W = 190; const NODE_H = 50; const ROW_H = 64
const short = (t, n) => (t.length > n ? `${t.slice(0, n - 1)}…` : t)

/* Flow graph: sources -> context window -> model -> outputs, built from the source rows. Line style (and the word on the line)
   shows how the data was handled. Outputs are not recorded, so that node says so. */
function FlowGraph({ flow, sel, onSelect, modelLabel }) {
  const rows = Math.max(flow.sources.length, 1)
  const H = 20 + rows * ROW_H
  const cy = H / 2
  const ctxId = 'ctx'
  const on = id => sel === id
  const box = (id, x, y, w, h, t1, t2, dash) => (
    <g key={id} transform={`translate(${x},${y})`} tabIndex={0} role="button" aria-label={`${t1}, ${t2}`} aria-pressed={on(id)} onClick={() => onSelect(on(id) ? '' : id)}
      onKeyDown={ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); onSelect(on(id) ? '' : id) } }} style={{ cursor: 'pointer' }}>
      <rect width={w} height={h} rx="6" fill={on(id) ? '#0E3A47' : '#0A0E14'} stroke={on(id) ? '#22D3EE' : '#2A3543'} strokeWidth={on(id) ? 2.5 : 1} strokeDasharray={dash} />
      <text x={w / 2} y={h / 2 - 2} textAnchor="middle" fontSize="11" fontFamily="monospace" fill="#e5e7eb">{short(t1, Math.floor(w / 6.6))}</text>
      <text x={w / 2} y={h / 2 + 13} textAnchor="middle" fontSize="10" fontFamily="monospace" fill="#9ca3af">{short(t2, Math.floor(w / 6))}</text>
    </g>
  )
  return (
    <div className="overflow-auto">
      <svg viewBox={`0 0 1000 ${H}`} width="100%" style={{ minWidth: 900 }} role="img"
        aria-label={`Flow of data: ${flow.sources.length} source groups into the context window, then the model, then the outputs, which are not recorded. Each line is labelled with its data class and handling.`}>
        {flow.sources.map((s, i) => {
          const y = 10 + i * ROW_H
          const hd = HANDLING[s.handling]
          return (
            <g key={`e${s.id}`} opacity={sel && sel !== s.id && sel !== ctxId ? 0.35 : 1}>
              <path d={`M${SRC_X + SRC_W} ${y + NODE_H / 2} C 270 ${y + NODE_H / 2}, 270 ${cy}, 340 ${cy}`} fill="none" stroke={hd.color} strokeWidth={hd.width} strokeDasharray={hd.dash || undefined} />
              <text x={SRC_X + SRC_W + 6} y={y + NODE_H / 2 - 5} fontSize="9" fontFamily="monospace" fill="#cbd5e1">{short(edgeText(s), 34)}</text>
            </g>
          )
        })}
        <path d={`M490 ${cy} L560 ${cy}`} stroke={HANDLING.passed.color} strokeWidth="2" fill="none" />
        <text x="525" y={cy - 6} textAnchor="middle" fontSize="9" fontFamily="monospace" fill="#cbd5e1">after handling</text>
        <path d={`M690 ${cy} L790 ${cy}`} stroke="#6b7280" strokeWidth="1.5" strokeDasharray="3 4" fill="none" />
        {flow.sources.map((s, i) => box(s.id, SRC_X, 10 + i * ROW_H, SRC_W, NODE_H, s.label, `${s.tokensIn.toLocaleString()} tokens in`))}
        {box(ctxId, 340, cy - 45, 150, 90, 'Context window', `${flow.windowTokens.toLocaleString()} tokens`)}
        {box('model', 560, cy - 30, 130, 60, 'Model', modelLabel)}
        {box('outputs', 790, cy - 30, 200, 60, 'Outputs', 'not captured', '5 3')}
      </svg>
    </div>
  )
}

export default function Lineage({ runId = '', embedded = false } = {}) {
  const plannedShown = usePlannedShown()   // Trace this value and the source block are not built: shown only with Show planned features
  const user = useStore(s => s.user)
  const isAdmin = !!user && user.role === 'admin'
  const [params, setParams] = useSearchParams()
  const ws = useWsTo()
  const parsed = parseScope(params, { defaultRange: '24h' })
  const embeddedRun = isUuid(runId) ? runId.toLowerCase() : ''
  const wantsOverall = params.get('overall') === '1'
  const scope = embeddedRun ? runScope(embeddedRun)
    : supports('lineage', parsed.kind) && (parsed.kind === 'run' || parsed.kind === 'runs' || parsed.kind === 'session') ? parsed
    : wantsOverall ? overallScope('24h') : null          // null: nothing picked yet, the page asks for a run or Session ID
  const run = scope && scope.kind === 'run' ? scope.runId : ''
  const [state, setState] = useState({ key: null, data: null, error: null })
  const [sourceFilter, setSourceFilter] = useState('')
  const [sel, setSel] = useState('')
  const [askBlock, setAskBlock] = useState(null)
  const [traceExample, setTraceExample] = useState('secret')
  const [onlyImportant, setOnlyImportant] = useState(false)
  const key = !scope ? 'pick' : scope.kind === 'overall' ? 'all' : scopeParams(scope).toString()
  const url = !scope ? '' : scope.kind === 'overall' ? '/api/lineage' : run ? `/api/runs/${run}/lineage` : `/api/scope/lineage?${scopeParams(scope).toString()}`

  useEffect(() => {
    if (!url) return undefined
    let dead = false
    fetchJson(url)
      .then(d => { if (!dead) setState({ key, data: d, error: null }) })
      .catch(e => { if (!dead) setState({ key, data: null, error: errText(e) }) })
    return () => { dead = true }
  }, [url, key])

  const loading = !!scope && state.key !== key
  const data = loading ? null : state.data
  const nodes = arr(data && data.nodes)
  const summary = (data && data.summary) || {}
  const sourceTypes = useMemo(() => kindsOf(nodes), [nodes])
  const important = useMemo(() => importantNodes(nodes), [nodes])
  const shown = onlyImportant ? important : nodes
  const filtered = useMemo(() => filterNodes(shown, sourceFilter), [shown, sourceFilter])
  const flow = useMemo(() => flowModel(shown), [shown])
  const tiles = useMemo(() => kpiTiles(summary, nodes), [summary, nodes])
  const cutNote = truncationNote(nodes.length, data)
  const selected = flow.sources.find(s => s.id === sel) || null
  const setScope = sc => {
    const p = new URLSearchParams(params)
    for (const k of ['run', 'runs', 'session', 'range', 'window', 'overall']) p.delete(k)
    if (sc.kind === 'overall') p.set('overall', '1'); else for (const [k, v] of scopeParams(sc)) p.set(k, v)
    setParams(p); setSel(''); setOnlyImportant(false)
  }
  const blockWhy = !isAdmin ? 'needs the manage privilege on the namespace (ask an admin)' : BLOCK_SOURCE ? '' : noDataText('lineage.block_source').why.replace('Not captured yet: ', '')
  const blockedSources = flow.sources.filter(s => s.handling === 'blocked')
  const why = n => [n.blocked_count > 0 ? `${n.blocked_count} row(s) blocked` : '', n.redacted ? 'redacted' : '',
    nodeClasses(n).includes('secret') ? 'secret found' : '', nodeClasses(n).includes('personal-data') ? 'personal data found' : ''].filter(Boolean).join(' · ')
  const scopeWord = !scope ? '' : scope.kind === 'session' ? 'this Session ID' : scope.kind === 'runs' ? 'these runs' : scope.kind === 'run' ? 'this run' : 'all runs, last 24 hours'
  const sub = data && data.family_count > data.run_count ? ` and ${data.family_count - data.run_count} subagent run(s)` : ''

  return (
    <div className="space-y-6">
      {embedded ? (
        <div className="text-[11px] text-gray-500 font-mono" data-testid="lineage-embedded">Where this run's data came from and where it went. <Link to={ws(scopeUrl('/runs/lineage', runScope(run)))} className="text-cyan-300 hover:underline">Open on the Lineage page</Link> · <EntityLink bare kind="run" id={run} sub="provenance" className="text-cyan-300 hover:underline"><>Provenance</></EntityLink> · <Link to={scopeUrl('/runs/lineage', overallScope('24h'), { overall: '1' })} className="text-cyan-300 hover:underline" data-testid="overall-lineage-link">Open overall lineage</Link> · <Link to={topologyUrl(runScope(run))} className="text-cyan-300 hover:underline">Topology of this run</Link></div>
      ) : null}
      {embedded ? null : (
        <div className="space-y-3">
          <PageFrame heading={<h1 className="text-lg font-bold text-white">Lineage</h1>}
            chips={<>
              <InfoTip label="What lineage shows">Where the data in a prompt came from and where it went: each source, how it was handled (passed, compressed, redacted, blocked), and what reached the model. Pick one run or one session.</InfoTip>
              {run ? <Link to={runTabUrl(run, 'overview')} className="cc-text-label font-mono text-cyan-300 hover:underline">Open the run</Link> : null}
            </>} />
          <ScopeBar scope={scope || overallScope('24h')} setScope={setScope} view="lineage" rangeNote={NOT_AVAILABLE.range}
            note={scope && scope.kind === 'overall' ? 'Up to 200 of the newest rows are read; more may exist.' : ''} overallLabel="Show overall (24 h)">
            <NoData id="scope.lineage_range" compact />
          </ScopeBar>
        </div>
      )}

      {!scope ? (
        <div className="glass-card p-6 space-y-2" data-testid="lineage-pick">
          <div className="text-sm font-bold text-white">Pick a run or Session ID</div>
          <div className="text-xs font-mono text-gray-400">Search above by run title, run id or session id. <InfoTip label="About Lineage">Lineage is the story of one piece of work.</InfoTip></div>
          <Link to="/runs/lineage?overall=1" className="text-xs font-mono text-cyan-300 hover:underline">Or open the overall view (last 24 hours, up to 200 rows) →</Link>
        </div>
      ) : loading ? <LoadingSkeleton rows={6} /> : state.error ? (
        <Alert>{state.error}</Alert>
      ) : (
        <>
          {scope.kind !== 'overall' && data && data.run_count ? (
            <div className="text-[11px] font-mono text-gray-400" data-testid="lineage-covers">
              {scope.kind === 'session' ? `Session ID ${scope.sessionId}: ` : ''}{data.run_count} run{data.run_count === 1 ? '' : 's'}{sub}
              <InfoTip className="ml-1" label="What this covers">Over {scope.kind === 'run' ? 'its' : 'their'} whole life. A subagent run is counted with its parent.</InfoTip>
              {arr(data.runs).slice(0, 6).map(r => <Link key={r.run_id} to={ws(scopeUrl('/runs/lineage', runScope(r.run_id)))} className="ml-2 text-cyan-300 hover:underline" title={r.run_id}>{(r.title || r.run_id.slice(0, 8)).slice(0, 28)}</Link>)}
            </div>
          ) : null}

          <div className="grid grid-cols-2 lg:grid-cols-4 gap-4" data-testid="lineage-kpis">
            {tiles.map(t => <StatCard key={t.id} label={t.label} value={t.value} sub={t.sub} />)}
          </div>
          {cutNote ? <div className="text-[11px] text-gray-500" data-testid="lineage-cut">Tiles cover every packet in the last 24 hours; the list below is the newest only ({cutNote}).</div> : null}

          <div className="flex flex-wrap items-center gap-3" data-testid="lineage-important-bar">
            <button type="button" aria-pressed={onlyImportant} onClick={() => setOnlyImportant(v => !v)} data-testid="lineage-important-btn"
              className={`px-3 py-1.5 text-xs font-mono rounded border ${onlyImportant ? 'border-red-400/50 bg-red-500/10 text-red-200' : important.length ? 'border-yellow-400/40 text-yellow-200 hover:bg-yellow-500/10' : 'border-white/10 text-gray-400 hover:text-white'}`}>
              {onlyImportant ? 'Showing only what matters · show all' : `Show what matters (${important.length})`}
            </button>
            <span className="text-[11px] font-mono text-gray-500">{important.length ? 'Sources with blocked or redacted rows, personal data or secrets.' : 'No source had blocked or redacted rows, personal data or secrets.'}</span>
          </div>
          {onlyImportant && important.length ? (
            <div className="glass-card p-4 space-y-1" data-testid="lineage-important">
              <h3 className="text-sm font-bold text-white">What matters</h3>
              <ul className="text-xs font-mono space-y-1">
                {important.map(n => <li key={n.source} className="text-gray-300"><span className="text-white break-all">{n.source}</span> <span className="text-yellow-300">{why(n)}</span></li>)}
              </ul>
              <Link to="/guard" className="text-[11px] font-mono text-cyan-300 hover:underline">Open the guard rules →</Link>
            </div>
          ) : null}

          <Collapsible testid="lineage-flow" title={`Flow for ${scopeWord}`} summary={`${flow.sources.length} source group(s) · ${flow.windowTokens.toLocaleString()} tokens in the window`}
            actions={<span className="text-[11px] font-mono text-gray-500">Click a node for detail</span>}>
            {!nodes.length ? <div className="text-xs text-gray-500 font-mono">No lineage rows{scope.kind === 'overall' ? ' in the last 24 hours' : ' recorded for ' + scopeWord}.</div> : !flow.sources.length ? <div className="text-xs text-gray-500 font-mono">Nothing to show with only what matters.</div> : (
              <>
                <FlowGraph flow={flow} sel={sel} onSelect={setSel} modelLabel="model calls" />
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] font-mono text-gray-400" data-testid="lineage-legend">
                  <span>Line style = handling:</span>
                  {HANDLING_LIST.map(h => (
                    <span key={h.id} className="flex items-center gap-1.5">
                      <svg width="34" height="8" aria-hidden="true"><line x1="0" y1="4" x2="34" y2="4" stroke={h.color} strokeWidth={h.width} strokeDasharray={h.dash || undefined} /></svg>
                      {h.word}{h.captured === false ? <> <NoData id="lineage.tokenized" compact /></> : null}
                    </span>
                  ))}
                  <InfoTip label="How to read the labels" align="right">
                    {flow.hiddenKinds ? <div className="mb-1">{flow.hiddenKinds + 1} smaller source kinds are joined as 'Other sources'.</div> : null}
                    Edge label = class, then handling. Class shows only what the detectors found (personal data, secret); other classes are not captured. Outputs are not captured. <NoData id="lineage.outputs" compact />
                  </InfoTip>
                </div>
              </>
            )}
            <div className="grid grid-cols-1 md:grid-cols-[1fr_1fr] gap-4">
              <div className="text-xs font-mono space-y-1" data-testid="lineage-detail">
                {!sel ? <div className="text-gray-600">Select a node to see how it was handled.</div> : sel === 'outputs' ? (
                  <><div className="text-sm font-bold text-white">Outputs</div><NoData id="lineage.outputs" /></>
                ) : sel === 'ctx' ? (
                  <><div className="text-sm font-bold text-white">Context window</div>
                    <div className="text-gray-400">{flow.windowTokens.toLocaleString()} tokens from these sources after handling ({flow.totalIn.toLocaleString()} before). <InfoTip label="What else is in the prompt">The assembled prompt also holds system, tools and history; see the run's Context tab.</InfoTip></div>
                    {run ? <Link to={runTabUrl(run, 'context')} className="text-cyan-300 hover:underline">Open the Context tab →</Link> : null}</>
                ) : sel === 'model' ? (
                  <><div className="text-sm font-bold text-white">Model</div><div className="text-gray-400">Receives the context window. <InfoTip label="About the model node">Which model is not part of the lineage rows.</InfoTip></div></>
                ) : selected ? (
                  <>
                    <div className="text-sm font-bold text-white break-words">{selected.label}</div>
                    <div className="text-gray-400">{selected.tokensIn.toLocaleString()} tokens in, {selected.tokensOut.toLocaleString()} out · {selected.rows} row(s) · class {selected.classes.length ? selected.classes.join(', ') : <NoData id="lineage.classes" compact />}</div>
                    <div className="text-gray-300">Handling: {HANDLING[selected.handling].word}{selected.blockedRows ? ` (${selected.blockedRows} blocked row(s))` : ''}.</div>
                    <div className="text-gray-500 break-words">Sources: {selected.members.slice(0, 6).join(', ')}{selected.members.length > 6 ? ` and ${selected.members.length - 6} more` : ''}</div>
                    <div className="flex flex-wrap gap-x-3 gap-y-1 pt-1 items-center">
                      <Link to="/guard" className="text-cyan-300 hover:underline">Open the guard rule →</Link>
                      {run ? <Link to={runTabUrl(run, 'turns')} className="text-cyan-300 hover:underline">Open the turn →</Link>
                        : <span aria-disabled="true" className="text-gray-600 cursor-not-allowed">Open the turn (not available: choose a single run)</span>}
                    </div>
                    {(plannedShown || !isAdmin || BLOCK_SOURCE) ? <div className="flex flex-wrap items-center gap-2">
                      <button type="button" disabled={!!blockWhy} aria-disabled={!!blockWhy} title={blockWhy || `Block ${selected.label} for this namespace`}
                        onClick={() => setAskBlock(selected)} className="px-2 py-1 rounded bg-white/5 text-gray-200 disabled:text-gray-600 disabled:cursor-not-allowed">Block this source</button>
                      {blockWhy ? <InfoTip label="Why blocking is not available">Not available: {blockWhy}. Block needs the manage privilege on the namespace; without it the button is disabled with that reason.</InfoTip> : null}
                    </div> : null}
                  </>
                ) : <div className="text-gray-600">That node is no longer in the graph.</div>}
              </div>
              <div className="text-xs font-mono space-y-1">
                {blockedSources.length ? (
                  <div className="text-red-300">{blockedSources.length} source group(s) had blocked rows: {blockedSources.map(s => s.label).join(', ')}.</div>
                ) : <div className="text-gray-500">No source had blocked rows.</div>}
              </div>
            </div>
            <Guide answers="Where data came from, how it was handled, and what reached the model."
              watch="A source with blocked or redacted rows, or personal data and secrets in a source you did not expect."
              healthy={!blockedSources.length} action={{ label: 'Open the guard rules', to: '/guard' }} />
          </Collapsible>

          {plannedShown ? <Collapsible testid="lineage-trace" title="Trace this value" defaultOpen={false} summary="Not available yet">
            <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Example value">
              <input disabled aria-disabled="true" placeholder="Paste a value to trace" title={noDataText('lineage.trace_value').why} className="bg-black/40 border border-white/10 rounded px-2 py-1 text-[11px] text-gray-600 font-mono cursor-not-allowed" />
              {[['secret', 'Example: a secret'], ['pii', 'Example: a personal value']].map(([k, l]) => (
                <button key={k} type="button" disabled aria-disabled="true" aria-pressed={traceExample === k} onClick={() => setTraceExample(k)}
                  className="px-2 py-1 text-xs font-mono rounded text-gray-600 cursor-not-allowed">{l}</button>
              ))}
            </div>
            <NoData id="lineage.trace_value" />
          </Collapsible> : null}

          <Collapsible testid="lineage-sources" title="Sources" summary={listSummary(filtered.length, nodes.length, data)}>
            {sourceTypes.length > 0 && (
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-xs text-gray-500">Filter by source:</span>
                <button onClick={() => setSourceFilter('')} className={`px-3 py-1 text-xs rounded-lg transition-colors ${!sourceFilter ? 'bg-blue-500/20 text-blue-400' : 'bg-cc-surface-2 text-gray-400 hover:text-gray-200'}`}>All</button>
                {sourceTypes.map(st => (
                  <button key={st} onClick={() => setSourceFilter(st === sourceFilter ? '' : st)}
                    className={`px-3 py-1 text-xs rounded-lg transition-colors ${sourceFilter === st ? 'bg-blue-500/20 text-blue-400' : 'bg-cc-surface-2 text-gray-400 hover:text-gray-200'}`}>{st}</button>
                ))}
              </div>
            )}
            <div className="bg-cc-surface rounded-xl border border-cc-border overflow-hidden">
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-cc-border text-gray-500 text-xs">
                      <th className="text-left px-4 py-3 font-medium">Source</th>
                      <th className="text-right px-4 py-3 font-medium">Input Tokens</th>
                      <th className="text-right px-4 py-3 font-medium">Output Tokens</th>
                      <th className="text-right px-4 py-3 font-medium">Savings %</th>
                      <th className="text-left px-4 py-3 font-medium">Transformations</th>
                      <th className="text-left px-4 py-3 font-medium">Classes</th>
                      <th className="text-left px-4 py-3 font-medium">Timestamp</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filtered.length === 0 ? (
                      <tr><td colSpan={7} className="px-4 py-8 text-center text-gray-600">No lineage data available</td></tr>
                    ) : filtered.map((node, i) => {
                      const savings = savingsPct(node)
                      const classes = nodeClasses(node)
                      return (
                        <tr key={i} className={`border-b border-cc-border last:border-0 hover:bg-white/[0.02] ${isImportant(node) ? 'bg-yellow-500/[0.04]' : ''}`} data-kind={sourceKind(node.source)}>
                          <td className="px-4 py-3 text-gray-300 font-mono text-xs">{node.source}</td>
                          <td className="px-4 py-3 text-right text-gray-400">{Number(node.input_tokens).toLocaleString()}</td>
                          <td className="px-4 py-3 text-right text-gray-400">{Number(node.output_tokens).toLocaleString()}</td>
                          <td className="px-4 py-3 text-right"><span className={savings > 0 ? 'text-green-400' : 'text-gray-500'}>{savings.toFixed(1)}%</span></td>
                          <td className="px-4 py-3">
                            <div className="flex gap-1 flex-wrap">
                              {arr(node.transformations).length > 0 ? node.transformations.map((t, j) => <TransformBadge key={j} name={t} />) : <span className="text-xs text-gray-600">none</span>}
                            </div>
                          </td>
                          <td className="px-4 py-3 font-mono text-xs" data-testid="lineage-classes">
                            {classes.length ? classes.map(c => <span key={c} className="mr-1 text-gray-300">#{c}</span>) : <NoData id="lineage.classes" compact />}
                          </td>
                          <td className="px-4 py-3 text-xs text-gray-500">{node.timestamp ? new Date(node.timestamp).toLocaleString() : ''}</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          </Collapsible>
        </>
      )}
      {askBlock ? (
        <ConfirmDialog title={`Block ${askBlock.label} for this namespace?`} danger confirmLabel="Block this source"
          body="New requests carrying this source are refused."
          onConfirm={() => BLOCK_SOURCE(askBlock)} onClose={() => setAskBlock(null)} />
      ) : null}
    </div>
  )
}
