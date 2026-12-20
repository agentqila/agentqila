import { useState, useEffect, useRef } from 'react'
import { useStore } from '../store'
import Alert from '../components/ds/Alert'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import { breakpointSocketUrl, socketRefusal } from '../debuggerSocket'
import { loadBreakpointEvents, saveBreakpointConditions } from '../ds/breakpointConfig'
import PageFrame from '../components/ds/PageFrame'

const TRIGGERS = ['pii_detected', 'guardrail_triggered', 'quality_below', 'budget_above', 'always']
const MODES = ['dev', 'prod']
const ACTIONS = ['pause', 'redact', 'block', 'alert', 'log']

export default function Debugger() {
  const { breakpointEvents, addBreakpointEvent, activeBreakpoint, setActiveBreakpoint } = useStore(useShallow(s => ({ breakpointEvents: s.breakpointEvents, addBreakpointEvent: s.addBreakpointEvent, activeBreakpoint: s.activeBreakpoint, setActiveBreakpoint: s.setActiveBreakpoint })))
  const [conditions, setConditions] = useState([])
  const [newCond, setNewCond] = useState({ name: '', trigger: 'pii_detected', threshold: 0.85, mode: 'dev', action: 'pause', source_filter: '', alert_url: '' })
  const wsRef = useRef(null)
  const [socketNote, setSocketNote] = useState('')
  const [saveNote, setSaveNote] = useState('')

  // Load events on mount
  useEffect(() => {
    loadBreakpointEvents(apiFetch).then(data => { useStore.getState().setBreakpointEvents(data) })
  }, [])

  // WebSocket for real-time breakpoint events
  useEffect(() => {
    // Same origin only: the session cookie (set at sign-in and on page load) is scoped to this path.
    const ws = new WebSocket(breakpointSocketUrl(window.location))
    wsRef.current = ws
    ws.onopen = () => setSocketNote('')
    ws.onclose = (evt) => setSocketNote(socketRefusal(evt.code))

    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data)
        if (data.type === 'breakpoint_hit') {
          setActiveBreakpoint(data)
          addBreakpointEvent(data)
        } else if (data.type === 'breakpoint_resumed') {
          setActiveBreakpoint(null)
          addBreakpointEvent(data)
        }
      } catch (_) {}
    }

    return () => ws.close()
  }, [])

  // The list on screen changes only when the server accepted it; a refusal puts the old list back and says so.
  const saveList = async (previous, updated) => {
    setSaveNote('')
    const r = await saveBreakpointConditions(apiFetch, updated)
    if (!r.ok) {
      setConditions(previous)
      setSaveNote(r.message)
    }
    return r.ok
  }

  const addCondition = async () => {
    if (!newCond.name) return
    const previous = conditions
    const updated = [...conditions, { ...newCond, enabled: true }]
    setConditions(updated)
    if (await saveList(previous, updated)) {
      setNewCond({ name: '', trigger: 'pii_detected', threshold: 0.85, mode: 'dev', action: 'pause', source_filter: '', alert_url: '' })
    }
  }

  const removeCondition = (index) => {
    const previous = conditions
    const updated = conditions.filter((_, j) => j !== index)
    setConditions(updated)
    return saveList(previous, updated)
  }

  const sendResume = (resolution) => {
    if (!activeBreakpoint || !wsRef.current) return
    wsRef.current.send(JSON.stringify({
      type: 'resume',
      breakpoint_id: activeBreakpoint.breakpoint_id,
      resolution,
    }))
    setActiveBreakpoint(null)
  }

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Debugger</h1>}>
      {saveNote && (
        <Alert title="Could not save">{saveNote}</Alert>
      )}
      {socketNote && (
        <Alert tone="warn" title="Live breakpoints are not connected">{socketNote}</Alert>
      )}

      {/* Active breakpoint banner */}
      {activeBreakpoint && (
        <div className="bg-red-500/20 border border-red-500/50 rounded-lg p-4">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-red-400 font-bold text-lg">Breakpoint Hit</h3>
              <p className="text-gray-300 text-sm mt-1">
                Reason: <span className="text-white font-medium">{activeBreakpoint.reason}</span>
                {activeBreakpoint.span_id && <> | Span: <span className="font-mono text-xs">{activeBreakpoint.span_id.slice(0, 8)}</span></>}
              </p>
            </div>
            <div className="flex gap-2">
              <button onClick={() => sendResume('resume')} className="px-4 py-2 bg-green-600 hover:bg-green-500 text-white rounded text-sm font-medium">Resume</button>
              <button onClick={() => sendResume('skip')} className="px-4 py-2 bg-yellow-600 hover:bg-yellow-500 text-white rounded text-sm font-medium">Skip</button>
            </div>
          </div>
          {activeBreakpoint.context && (
            <pre className="mt-3 p-3 bg-black/30 rounded text-xs text-gray-300 max-h-60 overflow-auto">
              {JSON.stringify(activeBreakpoint.context, null, 2)}
            </pre>
          )}
        </div>
      )}

      {/* Add breakpoint condition */}
      <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
        <h3 className="text-gray-200 font-semibold mb-3">Add Breakpoint Condition</h3>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          <input placeholder="Name" value={newCond.name} onChange={e => setNewCond({ ...newCond, name: e.target.value })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200" />
          <select value={newCond.trigger} onChange={e => setNewCond({ ...newCond, trigger: e.target.value })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200">
            {TRIGGERS.map(t => <option key={t} value={t}>{t}</option>)}
          </select>
          <select value={newCond.mode} onChange={e => setNewCond({ ...newCond, mode: e.target.value })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200">
            {MODES.map(m => <option key={m} value={m}>{m}</option>)}
          </select>
          <button onClick={addCondition} className="px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded text-sm font-medium">Add</button>
        </div>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mt-3">
          <input placeholder="Threshold (0.0-1.0)" type="number" step="0.05" min="0" max="1" value={newCond.threshold} onChange={e => setNewCond({ ...newCond, threshold: parseFloat(e.target.value) || 0 })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200" />
          <select value={newCond.action} onChange={e => setNewCond({ ...newCond, action: e.target.value })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200">
            {ACTIONS.map(a => <option key={a} value={a}>{a}</option>)}
          </select>
          <input placeholder="Source filter (optional)" value={newCond.source_filter} onChange={e => setNewCond({ ...newCond, source_filter: e.target.value })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200" />
          <input placeholder="Alert URL (optional)" value={newCond.alert_url} onChange={e => setNewCond({ ...newCond, alert_url: e.target.value })} className="bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200" />
        </div>
      </div>

      {/* Active conditions */}
      {conditions.length > 0 && (
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <h3 className="text-gray-200 font-semibold mb-3">Active Conditions ({conditions.length})</h3>
          <div className="space-y-2">
            {conditions.map((c, i) => (
              <div key={i} className="flex items-center justify-between bg-black/20 rounded px-3 py-2 text-sm">
                <span className="text-gray-300">
                  <span className="font-medium text-gray-100">{c.name}</span>
                  {' '}&mdash; {c.trigger}
                  {c.threshold > 0 && ` (threshold: ${c.threshold})`}
                  {' '}| {c.mode} | {c.action}
                  {c.source_filter && ` | source: ${c.source_filter}`}
                </span>
                <button onClick={() => removeCondition(i)} className="text-red-400 hover:text-red-300 text-xs">Remove</button>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Event log */}
      <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
        <h3 className="text-gray-200 font-semibold mb-3">Event Log</h3>
        {breakpointEvents.length === 0 ? (
          <p className="text-gray-500 text-sm">No breakpoint events yet.</p>
        ) : (
          <div className="space-y-1 max-h-80 overflow-auto">
            {breakpointEvents.map((evt, i) => (
              <div key={i} className="flex items-center gap-3 text-xs text-gray-400 py-1 border-b border-cc-border/30">
                <span className="font-mono">{new Date((evt.timestamp || 0) * 1000).toLocaleTimeString()}</span>
                <span className={`px-1.5 py-0.5 rounded ${evt.type === 'breakpoint_hit' ? 'bg-red-500/20 text-red-400' : 'bg-green-500/20 text-green-400'}`}>
                  {evt.type || evt.status || 'event'}
                </span>
                <span className="text-gray-300">{evt.condition || evt.reason || ''}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </PageFrame>
  )
}
