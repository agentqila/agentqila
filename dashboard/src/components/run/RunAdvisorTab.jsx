import React, { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import { arr, num, fetchJson, errText, severityStyle, fmtSaving, advisorEvidenceUrl, fmtPerOccurrence, advisorSummary, postJson, advisorActionBody, fmtApplied } from '../../runsShared'

/* Advisor tab (GET /api/runs/{id}/advisor): ranked fixes with an estimated $ value (or time lost), the
   assumption behind each estimate, evidence chips and copyable snippets. Read-only: nothing is applied for
   the user. Text is rendered as React text (escaped); snippets are shown in a <pre>. */

/* Copy without the async Clipboard API (http pages, older browsers): a hidden textarea + execCommand. */
function legacyCopy(text) {
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

function CopyButton({ text }) {
  const [done, setDone] = useState('')
  const copy = () => {
    const ok = () => setDone('Copied')
    const fallback = () => setDone(legacyCopy(text) ? 'Copied' : 'Select the text and copy it')
    try { navigator.clipboard.writeText(text).then(ok, fallback) } catch { fallback() }
  }
  return <button type="button" onClick={copy} className="text-[11px] font-mono text-cyan-300 hover:underline">{done || 'Copy'}</button>
}

function Snippet({ snippet }) {
  if (!snippet || typeof snippet.content !== 'string') return null
  return (
    <div className="mt-2">
      <div className="flex items-center gap-3 text-[11px] font-mono text-gray-400">
        <span>{snippet.path}</span><CopyButton text={snippet.content} />
      </div>
      <pre className="mt-1 p-2 rounded bg-black/40 text-[11px] text-gray-200 whitespace-pre-wrap break-words select-all">{snippet.content}</pre>
      {snippet.note ? <div className="text-[11px] font-mono text-gray-500 mt-1">{snippet.note}</div> : null}
    </div>
  )
}

function Evidence({ items, total, runId }) {
  const list = arr(items)
  if (!list.length) return null
  const cls = 'px-1.5 py-0.5 rounded text-[11px] font-mono border border-white/10'
  return (
    <div className="flex flex-wrap gap-1.5 mt-2">
      {list.map((ev, i) => {
        const to = advisorEvidenceUrl(ev, runId)
        return to
          ? <Link key={i} to={to} className={`${cls} text-cyan-300 hover:border-cyan-400/50`}>{ev.label}</Link>
          : <span key={i} className={`${cls} text-gray-400`}>{ev.label}</span>
      })}
      {num(total) > list.length ? <span className="text-[11px] font-mono text-gray-500 self-center">+{num(total) - list.length} more</span> : null}
    </div>
  )
}

export function FindingCard({ f, runId, footer = null }) {
  const sev = severityStyle(f.severity)
  const n = num(f.occurrences)
  const [open, setOpen] = useState(false)  // one line until clicked; details on demand
  return (
    <div className="glass-card px-4 py-2">
      <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
        className="w-full flex items-center gap-3 text-left">
        <span className="text-gray-500 w-3 shrink-0 font-mono text-xs">{open ? '▾' : '▸'}</span>
        <span className="text-[10px] font-mono uppercase px-1.5 py-0.5 rounded shrink-0" style={{ color: sev.color, border: `1px solid ${sev.color}` }}>{sev.label}</span>
        <span className="text-sm font-bold text-white truncate">{f.title}</span>
        <span className="text-[11px] font-mono text-gray-500 shrink-0">{n}×</span>
        <span className="ml-auto text-sm font-mono text-emerald-300 tabular-nums shrink-0">{fmtSaving(f)}</span>
      </button>
      {open ? (
        <div className="pl-6 pt-2 pb-1">
          <div className="text-[11px] font-mono text-gray-500">
            {n} occurrence{n === 1 ? '' : 's'}{fmtPerOccurrence(f) ? ` · ${fmtPerOccurrence(f)}` : ''}
          </div>
          {f.assumption ? <div className="text-[11px] font-mono text-gray-500 mt-0.5">{f.assumption}</div> : null}
          <p className="text-xs text-gray-200 mt-2">{f.fix}</p>
          <Snippet snippet={f.snippet} />
          <Evidence items={f.evidence} total={f.evidence_total} runId={runId} />
          {footer}
        </div>
      ) : null}
    </div>
  )
}

function ApplyButton({ f, runId, onDone }) {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const set = (applied) => {
    setBusy(true)
    setErr('')
    postJson('/api/advisor/actions', JSON.parse(advisorActionBody(f, runId, applied)))
      .then(() => onDone())
      .catch((e) => setErr(errText(e)))
      .finally(() => setBusy(false))
  }
  return (
    <div className="mt-3 flex items-center gap-3 text-[11px] font-mono">
      {f.applied
        ? <><span className="text-emerald-300">{fmtApplied(f.applied)}</span>
            <button type="button" disabled={busy} onClick={() => set(false)} className="text-gray-400 hover:text-white">Undo</button></>
        : <button type="button" disabled={busy} onClick={() => set(true)}
            className="px-2 py-1 rounded border border-cyan-400/40 text-cyan-300 hover:bg-cyan-500/10">Mark applied</button>}
      {err ? <span className="text-red-400">{err}</span> : null}
    </div>
  )
}

export default function RunAdvisorTab({ runId }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [state, setState] = useState({ runId: null, data: null, error: null })
  const [again, setAgain] = useState(0)
  const busy = useRef(false)
  const pending = useRef(false)
  const live = useRef(true)
  useEffect(() => () => { live.current = false }, [])

  // Same refresh rule as the Health tab: one fetch in flight, one follow-up; a failed refresh keeps the data.
  useEffect(() => {
    if (busy.current) { pending.current = true; return }
    busy.current = true
    fetchJson(`/api/runs/${runId}/advisor`)
      .then((d) => { if (live.current) setState({ runId, data: d, error: null }) })
      .catch((e) => { if (live.current) setState((cur) => ({ runId, data: cur.runId === runId ? cur.data : null, error: errText(e) })) })
      .finally(() => {
        busy.current = false
        if (pending.current && live.current) { pending.current = false; setAgain((n) => n + 1) }
      })
  }, [runId, debounced, again])

  const cur = state.runId === runId ? state : { data: null, error: null }
  const data = cur.data
  if (cur.error && !data) return <div className="text-xs text-red-400 font-mono">{cur.error}</div>
  if (!data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Analysing run…</div>
  const findings = arr(data.findings)
  return (
    <div className="space-y-3">
      {cur.error ? <div className="text-xs text-red-400 font-mono">Refresh failed: {cur.error}</div> : null}
      <div className="text-[11px] font-mono text-gray-400">
        {advisorSummary(findings, data.totals)}{findings.length ? ' · estimates use recorded usage at current prices' : ''}
      </div>
      {data.partial ? <div className="text-[11px] font-mono text-amber-300">Partial analysis: this run is larger than the Advisor reads at once; totals may be low.</div> : null}
      {!findings.length ? <div className="glass-card p-4 text-xs text-gray-400 font-mono">No findings for this run.</div> : null}
      {findings.map((f) => <FindingCard key={f.key} f={f} runId={runId}
        footer={<ApplyButton f={f} runId={runId} onDone={() => setAgain((n) => n + 1)} />} />)}
      {arr(data.gaps).length ? (
        <div className="glass-card p-3">
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono mb-1">Not checked</div>
          {arr(data.gaps).map((g, i) => <div key={i} className="text-[11px] font-mono text-gray-400">{g.reason}</div>)}
        </div>
      ) : null}
    </div>
  )
}
