import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useStore } from '../store'
import TraceFlowGraph from '../components/TraceFlowGraph'
import InfoTip from '../components/ds/InfoTip'
import CompareDashboard from '../components/ds/CompareDashboard'
import { NoData, NoCell } from '../components/ds/Wf'
import { useWsTo } from '../components/ds/useHubBase'
import { arr, fetchJson, errText } from '../runsShared'
import { pairOf, fmtValue, deltaText, betterBadge, stageNodes, stageTotal, stageStateWord, spanStateWord, diffWords, spanLine, summaryLine, pickerOptions, errorSentence, cleanId, shortId } from '../ds/compareRuns'

/* Runs > Compare: two runs side by side. The numbers, deltas, which side is better, the stage and span alignment and the
   text diff all come from GET /api/runs/compare (Rust); this page picks the runs, keeps them in the address (?a=&b=, so a
   comparison can be shared) and draws the answer. */

const SPAN_CAP = 100
const TONE = { good: 'text-emerald-300 bg-emerald-500/15', differs: 'text-amber-300' }
const SPAN_ROW = { differs: 'bg-amber-500/10', only_a: 'bg-rose-500/10', only_b: 'bg-sky-500/10', same: '' }
const STAGE_ROW = { changed: 'bg-amber-500/10', only_a: 'bg-rose-500/10', only_b: 'bg-sky-500/10', same: '' }
const DIFF_OP = { add: 'bg-emerald-500/15 text-emerald-200', del: 'bg-rose-500/15 text-rose-200', same: 'text-gray-400' }
const DIFF_MARK = { add: '+', del: '-', same: ' ' }

/* A searchable run picker: a search box narrows the list, the choice is a dropdown (a fixed set of runs, never typed text). */
function RunPicker({ side, value, onChange }) {
  const [text, setText] = useState('')
  const [debounced, setDebounced] = useState('')
  const [state, setState] = useState({ key: '', runs: null, error: null })
  const [attempt, setAttempt] = useState(0)
  useEffect(() => { const t = setTimeout(() => setDebounced(text.trim().slice(0, 64)), 250); return () => clearTimeout(t) }, [text])
  const key = `${debounced}|${attempt}`
  useEffect(() => {
    let dead = false
    const q = new URLSearchParams({ since: new Date(Date.now() - 30 * 24 * 3600e3).toISOString(), limit: '50', sort: 'recent' })
    if (debounced) q.set('q', debounced)
    fetchJson(`/api/runs?${q}`)
      .then((d) => { if (!dead) setState({ key, runs: arr(d && d.runs), error: null }) })
      .catch((e) => { if (!dead) setState({ key, runs: null, error: errText(e) }) })
    return () => { dead = true }
  }, [key]) // eslint-disable-line react-hooks/exhaustive-deps
  const options = useMemo(() => pickerOptions(state.runs, value), [state.runs, value])
  const loading = state.key !== key
  const letter = side.toUpperCase()
  return (
    <div className="glass-card p-3 space-y-2 min-w-0" data-testid={`compare-picker-${side}`}>
      <div className="text-xs font-bold text-white">Run {letter}</div>
      <input type="search" value={text} onChange={(e) => setText(e.target.value)} maxLength={64} aria-label={`Search runs for ${letter}`}
        placeholder="Search by id, title, agent, client or model" data-testid={`compare-search-${side}`}
        className="w-full px-2 py-1 text-xs font-mono bg-white/5 border border-white/10 rounded text-gray-200 placeholder:text-gray-500" />
      <select value={value || ''} onChange={(e) => onChange(e.target.value)} aria-label={`Run ${letter}`} data-testid={`compare-select-${side}`}
        className="w-full px-2 py-1 text-xs font-mono bg-white/5 border border-white/10 rounded text-gray-200">
        <option value="">{loading && !options.length ? 'Loading runs…' : `Choose run ${letter}`}</option>
        {options.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
      </select>
      {state.error ? (
        <div className="cc-text-label font-mono text-red-400" role="alert">
          The run list could not be read: {state.error}{' '}
          <button type="button" className="underline" onClick={() => setAttempt((n) => n + 1)} data-testid={`compare-picker-retry-${side}`}>Retry</button>
        </div>
      ) : state.runs && !options.length ? <div className="cc-text-label font-mono text-gray-400" role="status">No runs match in the last 30 days.</div> : null}
    </div>
  )
}

/* A quality score nobody recorded points at the register (why, and what would record it); other gaps read as text. */
function value(f, v) {
  return f.key === 'quality_score' && (v === null || v === undefined) ? <NoCell id="compare.quality" label="not recorded" /> : fmtValue(f, v)
}

function FactRow({ f }) {
  const badge = betterBadge(f)
  const differs = f.same === false
  return (
    <div className={`grid grid-cols-2 md:grid-cols-[minmax(8rem,12rem)_1fr_1fr_minmax(9rem,14rem)] gap-x-3 gap-y-0.5 px-2 py-1.5 text-xs font-mono border-b border-white/5 ${differs ? 'bg-amber-500/5' : ''}`}
      data-testid={`compare-fact-${f.key}`} data-differs={differs ? '1' : '0'}>
      <div className="col-span-2 md:col-span-1 text-gray-400">{f.label}</div>
      <div className="min-w-0 break-words text-gray-100" data-testid={`compare-fact-${f.key}-a`}><span className="md:hidden text-gray-500">A </span>{value(f, f.a)}</div>
      <div className="min-w-0 break-words text-gray-100" data-testid={`compare-fact-${f.key}-b`}><span className="md:hidden text-gray-500">B </span>{value(f, f.b)}</div>
      <div className="col-span-2 md:col-span-1 flex flex-wrap items-center gap-2">
        <span className={differs ? TONE.differs : 'text-gray-500'}>{deltaText(f)}</span>
        {badge ? <span className={`px-1.5 rounded ${TONE[badge.tone]}`} data-testid={`compare-better-${f.key}`}>{badge.text}</span> : null}
      </div>
    </div>
  )
}

function Stages({ d }) {
  const stages = arr(d.stages)
  const nodesA = useMemo(() => stageNodes(stages, 'a'), [stages])
  const nodesB = useMemo(() => stageNodes(stages, 'b'), [stages])
  const [graphs, setGraphs] = useState(false)
  if (!stages.length) return <div className="text-xs font-mono text-gray-400" role="status" data-testid="compare-stages-empty">Neither run recorded any pipeline steps.</div>
  const cell = (v) => (v ? `ran ${v.ran} of ${v.requests} · acted ${v.acted}${v.errors ? ` · errors ${v.errors}` : ''}${v.tokens_saved ? ` · saved ${Math.round(v.tokens_saved)} tok` : ''}` : 'not in this run')
  return (
    <div className="space-y-2">
      <div className="text-xs font-mono">
        {stages.map((s) => (
          <div key={s.component} className={`grid grid-cols-2 md:grid-cols-[minmax(8rem,12rem)_1fr_1fr_minmax(8rem,12rem)] gap-x-3 px-2 py-1.5 border-b border-white/5 ${STAGE_ROW[s.state] || ''}`}
            data-testid={`compare-stage-${s.component}`} data-state={s.state}>
            <div className="col-span-2 md:col-span-1 text-gray-300">{s.component}</div>
            <div className="min-w-0 break-words text-gray-100"><span className="md:hidden text-gray-500">A </span>{cell(s.a)}</div>
            <div className="min-w-0 break-words text-gray-100"><span className="md:hidden text-gray-500">B </span>{cell(s.b)}</div>
            <div className="col-span-2 md:col-span-1 text-gray-400">
              {s.state === 'changed' && s.delta ? `${s.delta.tokens_saved ? `${s.delta.tokens_saved > 0 ? '+' : ''}${Math.round(s.delta.tokens_saved)} tok saved` : 'counts differ'}` : stageStateWord(s.state)}
            </div>
          </div>
        ))}
      </div>
      <button type="button" onClick={() => setGraphs((g) => !g)} aria-expanded={graphs} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="compare-graphs-toggle">
        {graphs ? 'Hide the pipeline graphs' : 'Show the pipeline graph of each run'}
      </button>
      {graphs ? (
        <div className="grid gap-3 grid-cols-1" data-testid="compare-graphs">
          {[['A', nodesA, 'a'], ['B', nodesB, 'b']].map(([letter, nodes, side]) => (
            <div key={letter} className="glass-card p-2 min-w-0 overflow-x-auto">
              <div className="cc-text-label font-mono text-gray-400 mb-1">Run {letter}</div>
              <TraceFlowGraph nodes={nodes} steps={[]} usage={null} mode="window" total={stageTotal(stages, side)} selected="" onSelect={() => {}} />
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}

function Spans({ d }) {
  const sp = d.spans || { rows: [], summary: {} }
  const [only, setOnly] = useState(false)
  const [shown, setShown] = useState(SPAN_CAP)
  const rows = arr(sp.rows).filter((r) => !only || r.state !== 'same')
  if (!sp.total) return <div className="text-xs font-mono text-gray-400" role="status" data-testid="compare-spans-empty">Neither run has calls recorded.</div>
  const s = sp.summary || {}
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-3 cc-text-label font-mono text-gray-400">
        <span data-testid="compare-spans-summary">{s.same || 0} same · {s.differs || 0} differ · {s.only_a || 0} only in A · {s.only_b || 0} only in B</span>
        <label className="flex items-center gap-1 cursor-pointer"><input type="checkbox" checked={only} onChange={(e) => setOnly(e.target.checked)} data-testid="compare-spans-only" /> Differences only</label>
        <InfoTip label="How spans are aligned">The calls of the two runs are lined up by position (first with first), not by id: two runs share no ids. A pair differs when the kind, name or status differs, a duration is 1.5 times longer and at least 100 ms apart, or the tokens differ.</InfoTip>
      </div>
      <div className="text-xs font-mono">
        {rows.slice(0, shown).map((r) => (
          <div key={r.index} className={`grid grid-cols-[2rem_1fr] md:grid-cols-[2.5rem_1fr_1fr_minmax(7rem,11rem)] gap-x-3 px-2 py-1 border-b border-white/5 ${SPAN_ROW[r.state] || ''}`}
            data-testid="compare-span" data-state={r.state}>
            <div className="text-gray-500">{r.index}</div>
            <div className="min-w-0 break-words text-gray-100"><span className="md:hidden text-gray-500">A </span>{spanLine(r.a) || <span className="text-gray-500">none</span>}</div>
            <div className="min-w-0 break-words text-gray-100 col-start-2 md:col-start-auto"><span className="md:hidden text-gray-500">B </span>{spanLine(r.b) || <span className="text-gray-500">none</span>}</div>
            <div className="col-start-2 md:col-start-auto text-gray-400">{r.state === 'differs' ? diffWords(r.diffs) : spanStateWord(r.state)}</div>
          </div>
        ))}
      </div>
      {rows.length > shown ? <button type="button" className="cc-text-label font-mono text-cyan-300 hover:underline" onClick={() => setShown((n) => n + SPAN_CAP)}>Show {Math.min(SPAN_CAP, rows.length - shown)} more</button> : null}
      {sp.truncated ? <div className="cc-text-label font-mono text-amber-300">Only the first {arr(sp.rows).length} of {sp.total} positions are listed.</div> : null}
      {!rows.length ? <div className="cc-text-label font-mono text-gray-400" role="status">No differences in the calls listed.</div> : null}
    </div>
  )
}

function Content({ d }) {
  const c = d.content || {}
  if (!c.available) {
    return <div className="text-xs font-mono text-gray-300 p-3 rounded border border-white/10" role="status" data-testid="compare-content-note">Content not stored or not visible to you. {c.message} <NoData id="compare.content" /></div>
  }
  return (
    <div className="space-y-1" data-testid="compare-content">
      {c.truncated ? <div className="cc-text-label font-mono text-amber-300">Only the first lines of each conversation are compared.</div> : null}
      {!arr(c.ops).length ? <div className="text-xs font-mono text-gray-400" role="status">No conversation text was recorded for these runs.</div> : null}
      <pre className="text-xs font-mono whitespace-pre-wrap break-words overflow-x-auto">
        {arr(c.ops).map((o, i) => <div key={i} className={`px-2 ${DIFF_OP[o.op] || ''}`} data-op={o.op}>{DIFF_MARK[o.op]} {o.text}</div>)}
      </pre>
    </div>
  )
}

function StructureSource({ d }) {
  const st = d.structure || {}
  const src = d.sources || {}
  const cell = (v, has, key) => (!has ? <span className="text-gray-500">no execution tree</span> : v === null || v === undefined ? <span className="text-gray-500">not measured</span> : key === 'coverage_ratio' ? `${Math.round(v * 100)}%` : String(v))
  return (
    <div className="space-y-2 text-xs font-mono" data-testid="compare-structure">
      <div className="grid grid-cols-[minmax(8rem,12rem)_1fr_1fr] gap-x-3 px-2 cc-text-label text-gray-500"><div /><div>Run A</div><div>Run B</div></div>
      <div className="grid grid-cols-[minmax(8rem,12rem)_1fr_1fr] gap-x-3 px-2 py-1 border-b border-white/5" data-testid="compare-source-row">
        <div className="text-gray-400">Source</div>
        <div className="text-gray-100">{(src.a && src.a.path) || 'not recorded'}</div>
        <div className="text-gray-100">{(src.b && src.b.path) || 'not recorded'}</div>
      </div>
      {arr(st.rows).map((r) => (
        <div key={r.key} className="grid grid-cols-[minmax(8rem,12rem)_1fr_1fr] gap-x-3 px-2 py-1 border-b border-white/5" data-testid="compare-structure-row">
          <div className="text-gray-400">{r.label}</div><div className="text-gray-100">{cell(r.a, st.a_has_tree, r.key)}</div><div className="text-gray-100">{cell(r.b, st.b_has_tree, r.key)}</div>
        </div>
      ))}
      {st.note ? <div className="text-gray-300" role="status" data-testid="compare-structure-note">{st.note}</div> : null}
      {src.note ? <div className="text-gray-300" role="status" data-testid="compare-source-note">{src.note}</div> : null}
      {['a', 'b'].map((side) => arr(src[side] && src[side].not_carried).length ? (
        <div key={side} className="cc-text-label text-gray-400" data-testid={`compare-not-carried-${side}`}>
          Run {side.toUpperCase()} does not carry: {arr(src[side].not_carried).map((e) => `${e.what} (${e.surface})`).filter((x, i, a2) => a2.indexOf(x) === i).join('; ')}.
        </div>
      ) : null)}
    </div>
  )
}

function Section({ id, title, why, children }) {
  return (
    <section className="glass-card p-3 space-y-2" data-testid={`compare-section-${id}`}>
      <h2 className="text-sm font-bold text-white flex items-center gap-2">{title}{why ? <InfoTip label={`About ${title}`}>{why}</InfoTip> : null}</h2>
      {children}
    </section>
  )
}

export default function RunsCompare() {
  const [params, setParams] = useSearchParams()
  const ws = useWsTo()
  const { a, b } = pairOf(params)
  const tick = useStore((s) => s.debouncedEventCount)
  const [state, setState] = useState({ key: '', data: null, error: null })
  const [attempt, setAttempt] = useState(0)
  const [onlyDiff, setOnlyDiff] = useState(false)
  const key = a && b ? `${a}|${b}|${attempt}` : ''
  const setSide = useCallback((side, id) => {
    const p = new URLSearchParams(params)
    if (cleanId(id)) p.set(side, id); else p.delete(side)
    setParams(p)
  }, [params, setParams])
  useEffect(() => {
    if (!key) return undefined
    let dead = false
    fetchJson(`/api/runs/compare?a=${a}&b=${b}`)
      .then((d) => { if (!dead) setState({ key, data: d, error: null }) })
      // a failed refresh keeps the comparison already shown and says so next to it
      .catch((e) => { if (!dead) setState((cur) => ({ key, data: cur.key === key ? cur.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [key, tick]) // eslint-disable-line react-hooks/exhaustive-deps
  const cur = state.key === key ? state : { data: null, error: null }
  const d = cur.data
  const loading = !!key && !d && !cur.error
  const facts = arr(d && d.facts).filter((f) => !onlyDiff || f.same === false)
  const swap = () => { const p = new URLSearchParams(params); if (b) p.set('a', b); else p.delete('a'); if (a) p.set('b', a); else p.delete('b'); setParams(p) }
  const share = () => { try { navigator.clipboard?.writeText(window.location.href).catch(() => {}) } catch { /* no clipboard: the address bar has it */ } }
  return (
    <div className="space-y-4" data-testid="runs-compare">
      <div className="cc-text-label font-mono text-gray-500 flex items-center gap-2">
        Compare two runs side by side
        <InfoTip label="About comparing runs">Pick two runs. Facts, cost, tokens, cache, guard verdicts, the pipeline stages and the calls are set next to each other with the change from A to B. Conversation text is compared only when content storage is on and your role may read it. The address holds both runs, so you can share it.</InfoTip>
      </div>
      <div className="grid gap-3 md:grid-cols-2">
        <RunPicker side="a" value={a} onChange={(id) => setSide('a', id)} />
        <RunPicker side="b" value={b} onChange={(id) => setSide('b', id)} />
      </div>
      <div className="flex flex-wrap items-center gap-3 cc-text-label font-mono">
        <button type="button" onClick={swap} disabled={!a && !b} className="text-cyan-300 hover:underline disabled:text-gray-500 disabled:no-underline" data-testid="compare-swap">Swap A and B</button>
        <button type="button" onClick={share} disabled={!a || !b} className="text-cyan-300 hover:underline disabled:text-gray-500 disabled:no-underline" data-testid="compare-copy">Copy link to this comparison</button>
        {a ? <Link to={ws(`/runs/${a}`)} className="text-gray-400 hover:text-white">Open run A ({shortId(a)})</Link> : null}
        {b ? <Link to={ws(`/runs/${b}`)} className="text-gray-400 hover:text-white">Open run B ({shortId(b)})</Link> : null}
      </div>
      {!key ? <div className="text-xs font-mono text-gray-400 p-3 rounded border border-white/10" role="status" data-testid="compare-choose">Choose two runs to compare. {a || b ? 'One more.' : 'Tick Compare on two rows in the List, or use Compare with… on a run.'}</div> : null}
      {loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse" role="status">Comparing…</div> : null}
      {cur.error ? (
        <div className="text-xs text-red-400 font-mono" role="alert" data-testid="compare-error">
          {d ? 'Refresh failed: ' : ''}{errorSentence(cur.error)}{' '}
          <button type="button" className="underline" onClick={() => setAttempt((n) => n + 1)} data-testid="compare-retry">Retry</button>
        </div>
      ) : null}
      {d ? (
        <div className="space-y-4">
          <CompareDashboard facts={arr(d.facts)} />
          <div className="text-xs font-mono text-gray-200" data-testid="compare-summary" role="status">{summaryLine(d)}</div>
          <Section id="facts" title="Facts and figures" why="Status, models, cost, tokens, cache, guard verdicts and the quality score. The last column is the change from A to B, with the side that is better where better has a meaning (lower cost, more tokens saved). Tokens in and out are neutral: a bigger run is not a worse one.">
            <label className="flex items-center gap-1 cc-text-label font-mono text-gray-400 cursor-pointer"><input type="checkbox" checked={onlyDiff} onChange={(e) => setOnlyDiff(e.target.checked)} data-testid="compare-facts-only" /> Differences only</label>
            <div className="hidden md:grid grid-cols-[minmax(8rem,12rem)_1fr_1fr_minmax(9rem,14rem)] gap-x-3 px-2 cc-text-label font-mono text-gray-500"><div /><div>Run A · {shortId(d.a && d.a.run_id)}</div><div>Run B · {shortId(d.b && d.b.run_id)}</div><div>Change A to B</div></div>
            <div data-testid="compare-facts">{facts.map((f) => <FactRow key={f.key} f={f} />)}</div>
            {!facts.length ? <div className="text-xs font-mono text-gray-400" role="status">Every fact is the same.</div> : null}
          </Section>
          <Section id="structure" title="Structure and source" why="Where each run came in, and its execution tree (workflow, agents, tools, approvals) where it has one. Embedded runs record this tree; proxy runs do not, so a missing tree is said, not shown as zero.">
            <StructureSource d={d} />
          </Section>
          <Section id="stages" title="Pipeline stages" why="What AgentQila did to the requests of each run, stage by stage, from the recorded steps. A changed stage ran, acted or saved differently.">
            <Stages d={d} />
          </Section>
          <Section id="spans" title="Calls in order" why="Model calls, tool calls and subagent runs, lined up by order.">
            <Spans d={d} />
          </Section>
          <Section id="content" title="Conversation" why="A line diff of the prompts of the two runs, shown only when content storage is on and your role may read stored text.">
            <Content d={d} />
          </Section>
        </div>
      ) : null}
    </div>
  )
}
