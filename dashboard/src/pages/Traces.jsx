import { memo, useCallback, useEffect, useRef, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import { CONTENT_NONE, contentState } from '../contentState'
import EstimatedBadge from '../components/EstimatedBadge'
import LoadingSkeleton from '../components/LoadingSkeleton'
import SpanTree from '../components/ds/SpanTree'
import { readMode, writeMode } from '../ds/spanTree'
import { PAGE_CALLS, PAGE_MESSAGES, findSpan, mergeNewest, pageInfo, prependOlder, shouldReloadCalls, spanLabel, spanSignature } from '../ds/tracesLoad'

const SOURCE_COLORS = {
  tool:     { bg: 'bg-green-500',  text: 'text-green-400',  hex: '#22c55e' },
  user:     { bg: 'bg-blue-500',   text: 'text-blue-400',   hex: '#3b82f6' },
  system:   { bg: 'bg-purple-400', text: 'text-purple-400', hex: '#a78bfa' },
  response: { bg: 'bg-cyan-400',   text: 'text-cyan-400',   hex: '#22d3ee' },
  assistant:{ bg: 'bg-cyan-400',   text: 'text-cyan-400',   hex: '#22d3ee' },
}

function sourceColor(type) {
  return SOURCE_COLORS[type] || { bg: 'bg-gray-500', text: 'text-gray-400', hex: '#6b7280' }
}

const WaterfallBar = memo(function WaterfallBar({ call, maxLatency, onClick, selected }) {
  const pct = maxLatency > 0 ? Math.max(4, (call.latency_ms / maxLatency) * 100) : 4
  const col = sourceColor(call.source_type || call.role)
  return (
    <div
      className={`flex items-center gap-3 px-3 py-2 rounded cursor-pointer transition-colors ${selected ? 'bg-white/10' : 'hover:bg-white/5'}`}
      onClick={() => onClick(call)}
    >
      <div className="w-24 text-xs text-gray-500 truncate" title={call.source_type || call.role}>
        {call.source_type || call.role || 'unknown'}
      </div>
      <div className="flex-1 bg-cc-surface-2 rounded h-4 overflow-hidden">
        <div
          className={`h-full rounded transition-all ${col.bg}`}
          style={{ width: `${pct}%`, opacity: 0.85 }}
        />
      </div>
      <div className="w-16 text-xs text-gray-400 text-right">{call.latency_ms != null ? `${call.latency_ms}ms` : '—'}</div>
      {call.tokens_saved != null && call.tokens_saved > 0 && (
        <span className="px-2 py-0.5 text-xs rounded-full bg-green-500/10 text-green-400">
          -{call.tokens_saved}tk
        </span>
      )}
      <EstimatedBadge method={call.token_estimation_method} />
    </div>
  )
})

function ChatBubble({ msg }) {
  const isUser = msg.role === 'user'
  const isTool = msg.role === 'tool'
  const isSystem = msg.role === 'system'

  const bubbleClass = isUser
    ? 'ml-auto bg-blue-500/20 border-blue-500/30 text-blue-100'
    : isTool
    ? 'mr-auto bg-green-500/10 border-green-500/30 text-green-200'
    : isSystem
    ? 'mr-auto bg-purple-500/10 border-purple-500/30 text-purple-200'
    : 'mr-auto bg-cyan-500/10 border-cyan-500/30 text-cyan-200'

  const label = isUser ? 'User' : isTool ? 'Tool' : isSystem ? 'System' : 'Assistant'
  const labelClass = isUser ? 'text-blue-400' : isTool ? 'text-green-400' : isSystem ? 'text-purple-400' : 'text-cyan-400'

  const content = typeof msg.content === 'string'
    ? msg.content
    : Array.isArray(msg.content)
    ? msg.content.map(c => c.text || JSON.stringify(c)).join('\n')
    : JSON.stringify(msg.content)

  return (
    <div className={`max-w-[85%] rounded-xl border p-3 mb-3 ${bubbleClass}`}>
      <div className={`text-xs font-semibold mb-1 ${labelClass}`}>{label}</div>
      <div className="text-xs whitespace-pre-wrap break-words line-clamp-6">{content}</div>
      {msg.tokens_saved != null && msg.tokens_saved > 0 && (
        <span className="inline-block mt-1 px-2 py-0.5 text-xs rounded-full bg-green-500/10 text-green-400">
          Saved {msg.tokens_saved} tokens
        </span>
      )}
    </div>
  )
}

export default function Traces() {
  const { spans, setSpans, selectedSpanId, setSelectedSpanId, spanMessages, setSpanMessages, debouncedEventCount } = useStore(useShallow(s => ({ spans: s.spans, setSpans: s.setSpans, selectedSpanId: s.selectedSpanId, setSelectedSpanId: s.setSelectedSpanId, spanMessages: s.spanMessages, setSpanMessages: s.setSpanMessages, debouncedEventCount: s.debouncedEventCount })))
  const [calls, setCalls] = useState([])
  const [selectedCall, setSelectedCall] = useState(null)
  const [loadingSpans, setLoadingSpans] = useState(true)
  // The span whose calls are on screen and the row signature they were read for: a live tick re-reads them only when
  // the span's own row changed (ds/tracesLoad.js); only a different span blanks them.
  const shown = useRef({ shownSpanId: null, shownSignature: '' })
  const [loadingCalls, setLoadingCalls] = useState(false)
  const [loadingMessages, setLoadingMessages] = useState(false)
  const [msgsNote, setMsgsNote] = useState('')
  const [older, setOlder] = useState({ more: false, before: '', loading: false })
  const [view, setView] = useState(() => readMode(typeof localStorage === 'undefined' ? null : localStorage))
  const chooseView = useCallback(v => { setView(v); writeMode(typeof localStorage === 'undefined' ? null : localStorage, v) }, [])
  const spansReq = useRef(null)
  const callsReq = useRef(null)

  // Load the span list (small and indexed: read on every tick; the calls below are not)
  useEffect(() => {
    async function load() {
      if (spansReq.current) spansReq.current.abort()
      const ctl = spansReq.current = new AbortController()
      try {
        const res = await apiFetch('/api/spans?limit=20', { signal: ctl.signal })
        if (res.ok) {
          const data = await res.json()
          setSpans(data)
          if (data.length > 0 && !selectedSpanId) {
            setSelectedSpanId(data[0].span_id || data[0].id)
          }
        }
        setLoadingSpans(false)
      } catch (e) {
        if (!(e && e.name === 'AbortError')) setLoadingSpans(false)
      }
    }
    load()
    return () => { if (spansReq.current) spansReq.current.abort() }
  }, [debouncedEventCount])

  const openSpan = findSpan(spans, selectedSpanId)
  const selectedSig = spanSignature(openSpan)

  // Load calls + messages when the span changes or its own row changed (not on every live tick)
  useEffect(() => {
    if (!selectedSpanId) return
    if (!shouldReloadCalls(shown.current, selectedSpanId, openSpan)) return
    async function load() {
      if (callsReq.current) callsReq.current.abort()
      const ctl = callsReq.current = new AbortController()
      const switched = shown.current.shownSpanId !== selectedSpanId
      // Blank only when the span changed; a live refresh of the same span keeps the calls and messages on screen.
      if (switched) {
        setLoadingCalls(true)
        setLoadingMessages(true)
        setCalls([])
        setSpanMessages([])
        setSelectedCall(null)
        setOlder({ more: false, before: '', loading: false })
      }
      shown.current = { shownSpanId: selectedSpanId, shownSignature: selectedSig }
      try {
        const [callsRes, msgsRes] = await Promise.all([
          apiFetch(`/api/spans/${selectedSpanId}/calls?limit=${PAGE_CALLS}`, { signal: ctl.signal }),
          apiFetch(`/api/spans/${selectedSpanId}/messages?limit=${PAGE_MESSAGES}`, { signal: ctl.signal }),
        ])
        if (callsRes.ok) {
          const fresh = await callsRes.json()
          const info = pageInfo(callsRes.headers)
          setCalls(cur => (switched ? fresh : mergeNewest(cur, fresh)))
          // older rows already loaded keep their own cursor; the first page sets it
          setOlder(o => (switched || !o.before ? { more: info.more, before: info.before, loading: false } : o))
        }
        if (msgsRes.ok) {
          const msgs = await msgsRes.json()
          setSpanMessages(msgs)
          setMsgsNote(Array.isArray(msgs) && msgs.some(m => m.original_preview || m.compressed_preview) ? '' : CONTENT_NONE)
        } else {
          setMsgsNote(contentState(msgsRes.status, null).message)
        }
        setLoadingCalls(false)
        setLoadingMessages(false)
      } catch (e) {
        if (e && e.name === 'AbortError') return
        shown.current = { shownSpanId: null, shownSignature: '' }  // not read: the next change tries again
        setLoadingCalls(false)
        setLoadingMessages(false)
      }
    }
    load()
  }, [selectedSpanId, selectedSig])

  const loadOlder = useCallback(async () => {
    if (!older.before || older.loading) return
    setOlder(o => ({ ...o, loading: true }))
    try {
      const res = await apiFetch(`/api/spans/${selectedSpanId}/calls?limit=${PAGE_CALLS}&before=${encodeURIComponent(older.before)}`)
      if (res.ok) {
        const rows = await res.json()
        const info = pageInfo(res.headers)
        setCalls(cur => prependOlder(cur, rows))
        setOlder({ more: info.more, before: info.before, loading: false })
        return
      }
    } catch (e) { /* the button comes back */ }
    setOlder(o => ({ ...o, loading: false }))
  }, [selectedSpanId, older.before, older.loading])

  const maxLatency = calls.reduce((m, c) => Math.max(m, c.latency_ms || 0), 0)

  const selectedSpan = spans.find(s => (s.span_id || s.id) === selectedSpanId)

  return (
    <div className="space-y-4">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Traces</h1>}
        chips={loadingSpans ? <span className="text-xs text-gray-500">Loading spans…</span> : null} />

      {/* Span selector: the hierarchy (default) or the flat list */}
      <div className="space-y-2">
        <div className="flex items-center gap-3 flex-wrap">
          <label className="text-xs text-gray-500 uppercase tracking-wide" htmlFor="span-picker">Span</label>
          <div role="group" aria-label="Span list view" className="inline-flex rounded-lg border border-cc-border overflow-hidden" data-testid="span-view-toggle">
            {[['tree', 'Tree'], ['flat', 'Flat']].map(([v, label]) => (
              <button key={v} type="button" aria-pressed={view === v} onClick={() => chooseView(v)}
                className={`px-3 py-1 text-xs ${view === v ? 'bg-white/10 text-white' : 'text-gray-400 hover:text-white'}`}>{label}</button>
            ))}
          </div>
          {view === 'flat' && (
            <select
              id="span-picker"
              className="bg-cc-surface border border-cc-border text-gray-300 text-sm rounded-lg px-3 py-1.5 focus:outline-none focus:border-cc-accent"
              value={selectedSpanId || ''}
              onChange={e => setSelectedSpanId(e.target.value)}
            >
              {spans.length === 0 && <option value="">No spans</option>}
              {spans.map(s => {
                const id = s.span_id || s.id
                return (
                  <option key={id} value={id}>
                    {spanLabel(s)}
                  </option>
                )
              })}
            </select>
          )}
          {selectedSpan && (
            <div className="flex gap-2 text-xs text-gray-500">
              {selectedSpan.tokens_saved != null && (
                <span className="px-2 py-0.5 rounded-full bg-green-500/10 text-green-400">
                  {selectedSpan.tokens_saved?.toLocaleString()} tokens saved
                </span>
              )}
              {selectedSpan.avg_quality != null && (
                <span className="px-2 py-0.5 rounded-full bg-blue-500/10 text-blue-400">
                  quality {selectedSpan.avg_quality?.toFixed(3)}
                </span>
              )}
            </div>
          )}
        </div>
        {view === 'tree' && <SpanTree selectedId={selectedSpanId} onSelect={setSelectedSpanId} tick={debouncedEventCount} />}
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
        {/* LEFT: Waterfall */}
        <div className="bg-cc-surface rounded-xl border border-cc-border flex flex-col">
          <div className="px-4 py-3 border-b border-cc-border flex items-center justify-between">
            <h3 className="text-sm font-semibold text-gray-400">Call Waterfall</h3>
            <div className="flex items-center gap-3 text-xs text-gray-600">
              {Object.entries(SOURCE_COLORS).slice(0, 4).map(([k, v]) => (
                <span key={k} className="flex items-center gap-1">
                  <span className={`inline-block w-2 h-2 rounded-full ${v.bg}`} />
                  {k}
                </span>
              ))}
            </div>
          </div>
          <div className="flex-1 overflow-y-auto p-2 max-h-[480px]">
            {loadingCalls ? (
              <LoadingSkeleton rows={5} />
            ) : calls.length === 0 ? (
              <div className="text-center py-12 text-gray-600">No calls for this span</div>
            ) : (
              <>
                {older.more && (
                  <button type="button" className="w-full mb-1 py-1.5 text-xs text-gray-400 hover:text-white rounded bg-cc-surface-2" onClick={loadOlder} disabled={older.loading}>
                    {older.loading ? 'Loading…' : 'Load earlier calls'}
                  </button>
                )}
                {calls.map(c => (
                  <WaterfallBar
                    key={c.packet_id}
                    call={c}
                    maxLatency={maxLatency}
                    onClick={setSelectedCall}
                    selected={selectedCall != null && selectedCall.packet_id === c.packet_id}
                  />
                ))}
              </>
            )}
          </div>

          {/* Call detail */}
          {selectedCall && (
            <div className="border-t border-cc-border p-4">
              <h4 className="text-xs font-semibold text-gray-500 uppercase mb-2">Call Detail</h4>
              <div className="grid grid-cols-2 gap-2 text-xs">
                <div>
                  <div className="text-gray-500 mb-1">Original</div>
                  <div className="bg-cc-surface-2 rounded p-2 text-gray-300 max-h-32 overflow-y-auto whitespace-pre-wrap break-words">
                    {selectedCall.original_content || selectedCall.content || '—'}
                  </div>
                </div>
                <div>
                  <div className="text-gray-500 mb-1">Compressed</div>
                  <div className="bg-cc-surface-2 rounded p-2 text-gray-300 max-h-32 overflow-y-auto whitespace-pre-wrap break-words">
                    {selectedCall.compressed_content || selectedCall.compressed || '(same)'}
                  </div>
                </div>
              </div>
            </div>
          )}
        </div>

        {/* RIGHT: Conversation replay */}
        <div className="bg-cc-surface rounded-xl border border-cc-border flex flex-col">
          <div className="px-4 py-3 border-b border-cc-border">
            <h3 className="text-sm font-semibold text-gray-400">Conversation Replay</h3>
            {msgsNote && <span className="ml-2 text-xs text-gray-500">{msgsNote}</span>}
          </div>
          <div className="flex-1 overflow-y-auto p-4 max-h-[560px]">
            {loadingMessages ? (
              <LoadingSkeleton rows={4} />
            ) : spanMessages.length === 0 ? (
              <div className="text-center py-12 text-gray-600">No messages for this span</div>
            ) : (
              spanMessages.map((msg, i) => <ChatBubble key={i} msg={msg} />)
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
