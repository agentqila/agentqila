import React, { useEffect, useState } from 'react'
import InfoTip from './ds/InfoTip'
import Collapsible from './ds/Collapsible'
import { Link } from 'react-router-dom'
import { arr, fetchJson, errText, runTabUrl, isUuid, severityStyle, fmtFixLine, fmtAppliedBeforeAfter, fmtApplied } from '../runsShared'

/* Overview "Top fixes this week" (GET /api/advisor/top): the 5 highest-value Advisor findings across the week's
   runs, each linking to its runs, and before/after for fixes marked applied; below them the week's tool-approval
   fixes (tool_fixes: allow-rule suggestions, repeated refusals, approval drag), which are never marked applied. Loaded on its own so a slow scan
   never holds up the rest of the Overview. */
/* Open/closed state that survives a reload; the storage can be missing or blocked, so every access is guarded. */
function useRemembered(key, initial) {
  const [open, setOpen] = useState(() => {
    try { const v = window.localStorage.getItem(key); return v === null ? initial : v === '1' } catch { return initial }
  })
  const set = (next) => {
    setOpen(next)
    try { window.localStorage.setItem(key, next ? '1' : '0') } catch { /* per-viewer convenience only */ }
  }
  return [open, set]
}

export default function TopFixesPanel({ refreshKey }) {
  const [state, setState] = useState({ data: null, error: null })
  const [toolsShown, setToolsShown] = useRemembered('cc_topfixes_tools_open', false)
  const [open, setOpen] = useState(null)  // key of the expanded fix, if any
  const [toolOpen, setToolOpen] = useState(null)  // the Tool approvals list expands on its own
  useEffect(() => {
    let dead = false
    fetchJson('/api/advisor/top')
      .then((d) => { if (!dead) setState({ data: d, error: null }) })
      .catch((e) => { if (!dead) setState((cur) => ({ data: cur.data, error: errText(e) })) })
    return () => { dead = true }
  }, [refreshKey])
  const d = state.data
  const fixes = arr(d && d.fixes)
  const applied = arr(d && d.applied)
  const toolFixes = arr(d && d.tool_fixes)  // weekly, from tool decisions; never marked applied (decision 12)
  const toolInfo = (d && d.tool_decisions) || {}
  const toolDecisions = Number.isInteger(toolInfo.decisions) ? toolInfo.decisions : null
  const toolPartial = toolInfo.partial === true
  const nFix = fixes.length + toolFixes.length
  const status = state.error && !d ? { text: 'Could not load fixes', tone: 'error' }
    : !d ? { text: 'Analysing runs…', tone: 'loading' }
    : (state.error || d.stale) ? { text: 'refresh failed: showing earlier results', tone: 'error' }
    : d.partial ? { text: 'partial: not every run was analysed', tone: 'warn' } : null
  return (
    <Collapsible title="Top fixes this week" testid="top-fixes-panel" defaultOpen={false} remember nested={false}
      count={d ? `${nFix} ${nFix === 1 ? 'fix' : 'fixes'}` : undefined} status={status} className="!p-3">
      <div className="text-[10px] font-mono text-gray-500">This week <InfoTip label="About this week">this week = sessions started in the last 7 days · repeated reads are per-session and not aggregated here</InfoTip></div>
      <div id="topfixes-body">
      {state.error && !d ? <div className="text-xs text-red-400 font-mono">Could not load fixes: {state.error}</div> : null}
      {!d && !state.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Analysing runs…</div> : null}
      {d && !fixes.length ? <div className="text-xs text-gray-500 font-mono">No fixes found in this week's runs.</div> : null}
      <div className="divide-y divide-white/5">
        {fixes.map((g) => {
          const sev = severityStyle(g.severity)
          const runs = arr(g.runs).filter((r) => isUuid(r.run_id))
          const isOpen = open === g.key
          return (
            <div key={g.key}>
              {/* One line per fix; the explanation, assumption and sessions open on click. */}
              <button type="button" onClick={() => setOpen(isOpen ? null : g.key)} aria-expanded={isOpen}
                className="w-full flex items-center gap-2 py-1.5 text-left text-xs font-mono text-gray-200 hover:bg-white/5 rounded">
                <span className="text-gray-500 w-3 shrink-0">{isOpen ? '▾' : '▸'}</span>
                <span className="shrink-0 w-14" style={{ color: sev.color }}>{sev.label}</span>
                <span className="truncate">{fmtFixLine(g)}</span>
                {g.applied ? <span className="ml-auto shrink-0 text-[10px] text-emerald-300">applied</span> : null}
              </button>
              {isOpen ? (
                <div className="pl-5 pb-2">
                  <div className="text-[11px] font-mono text-gray-400">{g.fix}</div>
                  {g.assumption ? <div className="text-[10px] font-mono text-gray-600 mt-1">Assumption: {g.assumption}</div> : null}
                  <div className="flex flex-wrap gap-2 mt-1">
                    {runs.slice(0, 5).map((r) => (
                      <Link key={r.run_id} to={runTabUrl(r.run_id, 'advisor')} title={r.title || r.run_id}
                        className="text-[11px] font-mono text-cyan-300 hover:underline truncate max-w-[16rem]">
                        session {r.run_id.slice(0, 8)}{r.title ? ` · ${r.title}` : ''}
                      </Link>
                    ))}
                    {g.runs_total > 5 ? <span className="text-[11px] font-mono text-gray-500">+{g.runs_total - 5} more</span> : null}
                  </div>
                  {g.applied ? <div className="text-[11px] font-mono text-emerald-300 mt-1">{fmtApplied(g.applied)}</div> : null}
                </div>
              ) : null}
            </div>
          )
        })}
      </div>
      {/* Tool approvals: rendered as text only (tool names come from the client); no "mark applied" here. */}
      {toolFixes.length ? (
        <div className="mt-3" data-testid="tool-fixes">
          <button type="button" onClick={() => setToolsShown(!toolsShown)} aria-expanded={toolsShown} aria-controls="topfixes-tools"
            className="flex items-center gap-2 text-[10px] uppercase tracking-wider text-gray-500 hover:text-gray-300 font-mono mb-1">
            <span aria-hidden="true" className={`text-xs transition-transform ${toolsShown ? 'rotate-90' : ''}`}>▶</span>
            Tool approvals · last 7 days{!toolsShown ? ` · ${toolFixes.length} ${toolFixes.length === 1 ? 'fix' : 'fixes'}` : ''}
          </button>
          <div id="topfixes-tools" hidden={!toolsShown}>
          {toolPartial ?<div className="text-[10px] font-mono text-amber-300 mb-1" data-testid="tool-fixes-partial">partial: based on the newest {toolDecisions !== null ? toolDecisions.toLocaleString('en-US') : ''} decisions</div> : null}
          <div className="divide-y divide-white/5">
            {toolFixes.map((g) => {
              const sev = severityStyle(g.severity)
              const isOpen = toolOpen === g.key
              const snip = g.snippet && typeof g.snippet.content === 'string' ? g.snippet : null
              const runs = arr(g.runs).filter((r) => isUuid(r.run_id))
              return (
                <div key={g.key}>
                  <button type="button" onClick={() => setToolOpen(isOpen ? null : g.key)} aria-expanded={isOpen}
                    className="w-full flex items-center gap-2 py-1.5 text-left text-xs font-mono text-gray-200 hover:bg-white/5 rounded">
                    <span className="text-gray-500 w-3 shrink-0">{isOpen ? '▾' : '▸'}</span>
                    <span className="shrink-0 w-14" style={{ color: sev.color }}>{sev.label}</span>
                    <span className="truncate">{fmtFixLine(g)}</span>
                  </button>
                  {isOpen ? (
                    <div className="pl-5 pb-2" data-testid="tool-fix-detail">
                      <div className="text-[11px] font-mono text-gray-400">{g.fix}</div>
                      {g.assumption ? <div className="text-[10px] font-mono text-gray-600 mt-1">Assumption: {g.assumption}</div> : null}
                      {snip ? <pre className="mt-1 p-2 rounded bg-black/40 text-[11px] text-gray-200 whitespace-pre-wrap break-words select-all">{snip.content}</pre> : null}
                      {snip && snip.note ? <div className="text-[10px] font-mono text-gray-600 mt-1">{snip.path} · {snip.note}</div> : null}
                      <div className="flex flex-wrap gap-2 mt-1">
                        {runs.slice(0, 5).map((r) => (
                          <Link key={r.run_id} to={runTabUrl(r.run_id, 'advisor')} title={r.run_id}
                            className="text-[11px] font-mono text-cyan-300 hover:underline truncate max-w-[16rem]">
                            session {r.run_id.slice(0, 8)}
                          </Link>
                        ))}
                        {g.runs_total > 5 ? <span className="text-[11px] font-mono text-gray-500">+{g.runs_total - 5} more</span> : null}
                      </div>
                    </div>
                  ) : null}
                </div>
              )
            })}
          </div>
          </div>
        </div>
      ) : null}
      {d && Array.isArray(d.tool_fixes) && !toolFixes.length && toolDecisions !== null ? (
        <div className="mt-3 text-[10px] font-mono text-gray-600" data-testid="tool-fixes-empty">
          {toolDecisions === 0
            ? 'Tool approvals: no tool decisions recorded in the last 7 days (or recording is off: CC_PROXY_TOOL_DECISIONS=0).'
            : `Tool approvals: ${toolDecisions.toLocaleString('en-US')} tool decisions in the last 7 days, no fixes${toolPartial ? ' (partial: newest decisions only)' : ''}.`}
        </div>
      ) : null}
      {applied.length ? (
        <div className="mt-3">
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono mb-1">Applied fixes</div>
          {applied.map((a) => (
            <div key={a.finding_key} className="text-[11px] font-mono text-gray-300">
              {a.title} · {fmtApplied(a)} · {fmtAppliedBeforeAfter(a)}
            </div>
          ))}
        </div>
      ) : null}
      </div>
    </Collapsible>
  )
}
