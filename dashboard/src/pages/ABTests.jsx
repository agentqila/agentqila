import { useEffect, useState } from 'react'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import { usePolling } from '../components/ds/usePolling'
import LoadingSkeleton from '../components/LoadingSkeleton'
import QualityHarness from '../components/QualityHarness'
import StoryTip from '../components/ds/StoryTip'
import { abTestsStory } from '../ds/tabStories'
import PageFrame from '../components/ds/PageFrame'

function StatusBadge({ status }) {
  const map = {
    running:   'bg-blue-500/10 text-blue-400 border-blue-500/30',
    completed: 'bg-green-500/10 text-green-400 border-green-500/30',
    failed:    'bg-red-500/10 text-red-400 border-red-500/30',
    pending:   'bg-yellow-500/10 text-yellow-400 border-yellow-500/30',
  }
  const cls = map[status?.toLowerCase()] || 'bg-gray-500/10 text-gray-400 border-gray-500/30'
  return (
    <span className={`px-2 py-0.5 text-xs rounded-full border ${cls}`}>
      {status || 'unknown'}
    </span>
  )
}

function WinnerBadge({ winner }) {
  if (!winner) return null
  return (
    <span className="px-2 py-0.5 text-xs rounded-full bg-yellow-500/10 text-yellow-400 border border-yellow-500/30">
      Winner: {winner}
    </span>
  )
}

function QualityBar({ label, value, winnerValue, color }) {
  const isWinner = value != null && winnerValue != null && value >= winnerValue
  return (
    <div className="flex items-center gap-2">
      <div className="w-12 text-xs text-gray-500">{label}</div>
      <div className="flex-1 bg-cc-surface-2 rounded h-2 overflow-hidden">
        <div
          className={`h-full rounded ${isWinner ? 'bg-green-500' : 'bg-gray-500'}`}
          style={{ width: `${Math.min(100, (value || 0) * 100)}%`, opacity: 0.8 }}
        />
      </div>
      <div className="w-10 text-xs text-right text-gray-400">{value?.toFixed(3) ?? '—'}</div>
      {isWinner && <span className="text-green-400 text-xs">✓</span>}
    </div>
  )
}

function TestRow({ test, expanded, onToggle }) {
  const a = test.variant_a || test.a || {}
  const b = test.variant_b || test.b || {}

  return (
    <>
      <tr
        className="hover:bg-white/5 cursor-pointer"
        onClick={onToggle}
      >
        <td className="px-4 py-3">
          <div className="flex items-center gap-2">
            <span className="text-gray-400">{expanded ? '▼' : '▶'}</span>
            <span className="font-mono text-xs text-gray-400">{test.test_id || test.id}</span>
          </div>
        </td>
        <td className="px-4 py-3 text-gray-300">{test.name || test.description || '—'}</td>
        <td className="px-4 py-3"><StatusBadge status={test.status} /></td>
        <td className="px-4 py-3 text-gray-400">{test.calls ?? test.total_calls ?? '—'}</td>
        <td className="px-4 py-3">
          <div className="flex flex-col gap-0.5">
            <span className="text-blue-400 text-xs">A: {a.avg_quality?.toFixed(3) ?? '—'}</span>
            <span className="text-green-400 text-xs">B: {b.avg_quality?.toFixed(3) ?? '—'}</span>
          </div>
        </td>
        <td className="px-4 py-3">
          <div className="flex flex-col gap-0.5">
            <span className="text-blue-400 text-xs">A: {a.tokens_saved?.toLocaleString() ?? '—'}</span>
            <span className="text-green-400 text-xs">B: {b.tokens_saved?.toLocaleString() ?? '—'}</span>
          </div>
        </td>
        <td className="px-4 py-3"><WinnerBadge winner={test.winner} /></td>
      </tr>
      {expanded && (
        <tr>
          <td colSpan={7} className="px-4 pb-4">
            <div className="bg-cc-surface-2 rounded-xl p-4 mt-1">
              <div className="grid grid-cols-2 gap-6">
                {/* Variant A */}
                <div>
                  <div className="text-xs font-semibold text-blue-400 mb-2">Variant A</div>
                  <div className="space-y-2">
                    <QualityBar label="Quality" value={a.avg_quality} winnerValue={b.avg_quality} color="blue" />
                    <QualityBar label="Compress" value={a.avg_compression} winnerValue={b.avg_compression} color="blue" />
                    <div className="flex justify-between text-xs mt-1">
                      <span className="text-gray-500">Calls</span>
                      <span className="text-gray-300">{a.calls ?? '—'}</span>
                    </div>
                    <div className="flex justify-between text-xs">
                      <span className="text-gray-500">Tokens Saved</span>
                      <span className="text-gray-300">{a.tokens_saved?.toLocaleString() ?? '—'}</span>
                    </div>
                    {a.level && (
                      <div className="flex justify-between text-xs">
                        <span className="text-gray-500">Level</span>
                        <span className="text-gray-300">{a.level}</span>
                      </div>
                    )}
                  </div>
                </div>
                {/* Variant B */}
                <div>
                  <div className="text-xs font-semibold text-green-400 mb-2">Variant B</div>
                  <div className="space-y-2">
                    <QualityBar label="Quality" value={b.avg_quality} winnerValue={a.avg_quality} color="green" />
                    <QualityBar label="Compress" value={b.avg_compression} winnerValue={a.avg_compression} color="green" />
                    <div className="flex justify-between text-xs mt-1">
                      <span className="text-gray-500">Calls</span>
                      <span className="text-gray-300">{b.calls ?? '—'}</span>
                    </div>
                    <div className="flex justify-between text-xs">
                      <span className="text-gray-500">Tokens Saved</span>
                      <span className="text-gray-300">{b.tokens_saved?.toLocaleString() ?? '—'}</span>
                    </div>
                    {b.level && (
                      <div className="flex justify-between text-xs">
                        <span className="text-gray-500">Level</span>
                        <span className="text-gray-300">{b.level}</span>
                      </div>
                    )}
                  </div>
                </div>
              </div>
              {test.conclusion && (
                <div className="mt-3 pt-3 border-t border-cc-border text-xs text-gray-400">
                  <span className="text-gray-500">Conclusion: </span>{test.conclusion}
                </div>
              )}
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

function LiveComparison({ liveAb }) {
  if (!liveAb.running && liveAb.A.length === 0 && liveAb.B.length === 0) return null

  return (
    <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
      <div className="flex items-center gap-3 mb-3">
        <h3 className="text-sm font-semibold text-gray-400">Live A/B Comparison</h3>
        {liveAb.running && (
          <span className="flex items-center gap-1.5 text-xs text-blue-400">
            <span className="inline-block w-2 h-2 rounded-full bg-blue-400 animate-pulse" />
            Running
          </span>
        )}
        {liveAb.testId && (
          <span className="text-xs text-gray-600 font-mono">{liveAb.testId}</span>
        )}
      </div>
      <div className="grid grid-cols-2 gap-4">
        {['A', 'B'].map(side => {
          const events = liveAb[side] || []
          const col = side === 'A' ? 'text-blue-400 border-blue-500/30' : 'text-green-400 border-green-500/30'
          const avgQuality = events.length > 0
            ? (events.reduce((s, e) => s + (e.quality_score || 0), 0) / events.length).toFixed(3)
            : '—'
          const totalSaved = events.reduce((s, e) => s + (e.tokens_saved || 0), 0)
          return (
            <div key={side} className={`bg-cc-surface-2 rounded-xl border p-3 ${col.split(' ')[1]}`}>
              <div className={`text-xs font-semibold mb-2 ${col.split(' ')[0]}`}>
                Variant {side} — {events.length} events
              </div>
              <div className="space-y-1 text-xs">
                <div className="flex justify-between">
                  <span className="text-gray-500">Avg Quality</span>
                  <span className="text-gray-300">{avgQuality}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-500">Tokens Saved</span>
                  <span className="text-green-400">{totalSaved.toLocaleString()}</span>
                </div>
              </div>
              {events.length > 0 && (
                <div className="mt-2 space-y-1 max-h-24 overflow-y-auto">
                  {events.slice(-5).map((e, i) => (
                    <div key={i} className="text-xs text-gray-500 truncate">
                      {e.message || e.content || JSON.stringify(e)}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

export default function ABTests() {
  const { abTests, setAbTests, liveAb } = useStore(useShallow(s => ({ abTests: s.abTests, setAbTests: s.setAbTests, liveAb: s.liveAb })))
  const [loading, setLoading] = useState(true)
  const [expanded, setExpanded] = useState(null)

  // Paused while the tab is hidden, refreshed when shown, jittered, backing off while the read fails.
  usePolling(() => {
    async function load() {
      const res = await apiFetch('/api/ab-tests?limit=20')
      if (res.ok) setAbTests(await res.json())
      setLoading(false)
    }
    return load()
  }, 15000, [])

  const tests = Array.isArray(abTests)
    ? abTests
    : abTests?.tests || abTests?.results || []

  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">A/B Tests<StoryTip story={loading ? null : abTestsStory(tests)} testid="abtests-story" /></h1>}
      chips={<span className="cc-text-meta text-gray-500">{tests.length} test{tests.length !== 1 ? 's' : ''}</span>}
    >

      {/* Live comparison panel */}
      <QualityHarness />
      <LiveComparison liveAb={liveAb} />

      {/* Results table */}
      <div className="bg-cc-surface rounded-xl border border-cc-border">
        <div className="px-4 py-3 border-b border-cc-border">
          <h3 className="text-sm font-semibold text-gray-400">Test Results</h3>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-gray-500 uppercase">
                <th className="px-4 py-2">ID</th>
                <th className="px-4 py-2">Name</th>
                <th className="px-4 py-2">Status</th>
                <th className="px-4 py-2">Calls</th>
                <th className="px-4 py-2">Quality A/B</th>
                <th className="px-4 py-2">Tokens Saved</th>
                <th className="px-4 py-2">Winner</th>
              </tr>
            </thead>
            <tbody className="text-gray-300 divide-y divide-cc-border">
              {loading ? (
                <tr><td colSpan={7} className="px-4 py-8 text-center text-gray-600">Loading…</td></tr>
              ) : tests.length === 0 ? (
                <tr><td colSpan={7} className="px-4 py-8 text-center text-gray-600">No A/B tests yet</td></tr>
              ) : tests.map((test, i) => {
                const id = test.test_id || test.id || i
                return (
                  <TestRow
                    key={id}
                    test={test}
                    expanded={expanded === id}
                    onToggle={() => setExpanded(expanded === id ? null : id)}
                  />
                )
              })}
            </tbody>
          </table>
        </div>
      </div>
    </PageFrame>
  )
}
