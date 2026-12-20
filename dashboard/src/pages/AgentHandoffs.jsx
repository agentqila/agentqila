import React, { useState, useEffect } from 'react'
import { apiFetch } from '../api'
import ClassicPage from '../components/ds/ClassicPage'
import HandoffReport, { num, arr, fmtModified, Empty } from '../components/HandoffReport'
import PageFrame from '../components/ds/PageFrame'

function AgentHandoffsBody() {
  const [sessions, setSessions] = useState(null)
  const [listError, setListError] = useState(null)
  const [selected, setSelected] = useState(null)
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)

  useEffect(() => {
    let dead = false
    apiFetch('/api/handoffs/sessions?limit=50')
      .then((r) => r.json())
      .then((d) => {
        if (dead) return
        const list = arr(d && d.sessions)
        setSessions(list)
        const pick = list.find((s) => num(s.subagents) > 0) || list[0]
        if (pick) setSelected({ project: pick.project, id: pick.id })
      })
      .catch((e) => !dead && setListError(String(e && e.message ? e.message : e)))
    return () => { dead = true }
  }, [])

  useEffect(() => {
    if (!selected) return
    let dead = false
    setLoading(true)
    setError(null)
    setData(null)
    apiFetch(`/api/handoffs/session/${encodeURIComponent(selected.project)}/${encodeURIComponent(selected.id)}`)
      .then((r) => r.json())
      .then((d) => {
        if (dead) return
        if (!d || d.error) setError((d && d.error) || 'empty response')
        else setData(d)
      })
      .catch((e) => !dead && setError(String(e && e.message ? e.message : e)))
      .finally(() => !dead && setLoading(false))
    return () => { dead = true }
  }, [selected])

  return (
    <div className="flex gap-4 h-full min-h-0">
      {/* Session list */}
      <aside className="w-72 shrink-0 glass-card p-3 overflow-y-auto" style={{ maxHeight: 'calc(100vh - 6rem)' }}>
        <h2 className="text-sm font-bold text-white mb-2">Sessions</h2>
        {listError ? <div className="text-xs text-red-400 font-mono">{listError}</div> : null}
        {!sessions && !listError ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading...</div> : null}
        {sessions && !sessions.length ? <Empty>No Claude Code sessions found</Empty> : null}
        <div className="space-y-1">
          {arr(sessions).map((s) => {
            const active = selected && selected.id === s.id && selected.project === s.project
            return (
              <button key={s.project + '/' + s.id}
                onClick={() => { if (!active) setSelected({ project: s.project, id: s.id }) }}
                className={`w-full text-left p-2 rounded border text-xs transition-colors ${active ? 'bg-cyan-500/10 border-cyan-500/30' : 'border-transparent hover:bg-white/5'}`}>
                <div className="text-gray-200 truncate">{s.title || s.id}</div>
                <div className="text-[10px] text-gray-500 font-mono mt-0.5 flex gap-2">
                  <span>{fmtModified(s.modified)}</span>
                  <span>{num(s.subagents)} sub</span>
                  <span>{num(s.size_mb).toFixed(1)} MB</span>
                </div>
              </button>
            )
          })}
        </div>
      </aside>

      {/* Report */}
      <div className="flex-1 min-w-0 space-y-4 overflow-y-auto" style={{ maxHeight: 'calc(100vh - 6rem)' }}>
        <PageFrame heading={<h1 className="text-lg font-bold text-white">Agent Handoffs</h1>} />

        {!selected && sessions ? <Empty>Select a session</Empty> : null}
        {loading ? <div className="text-sm text-cyan-400 font-mono animate-pulse">Analysing transcript...</div> : null}
        {error ? (
          <div className="p-4 rounded-lg bg-red-500/5 border border-red-500/20 text-red-300 text-xs font-mono">
            Could not build report: {error}
          </div>
        ) : null}

        {data && !loading ? (
          <HandoffReport data={data} />
        ) : null}
      </div>
    </div>
  )
}

// a classic (legacy) page: its Why and "Open the run page" above the unchanged body (plan 2026-11-08 slice S12)
export default function AgentHandoffs(props) {
  return <ClassicPage><AgentHandoffsBody {...props} /></ClassicPage>
}
