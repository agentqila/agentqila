import { useState, useEffect } from 'react'
import { apiFetch } from '../api'
import QualityHarness from '../components/QualityHarness'
import StoryTip from '../components/ds/StoryTip'
import { abCompareStory } from '../ds/tabStories'
import { BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer } from 'recharts'
import PageFrame from '../components/ds/PageFrame'

// harness: the Quality page shows the one quality harness on Compare setups and mounts this page with harness={false}.
export default function ABCompare({ harness = true }) {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [resetting, setResetting] = useState(false)

  const fetchData = async () => {
    setLoading(true)
    try {
      const res = await apiFetch('/api/ab/summary')
      const json = await res.json()
      setData(json)
    } catch (e) {
      setData({ error: e.message })
    }
    setLoading(false)
  }

  useEffect(() => { fetchData() }, [])

  const handleReset = async () => {
    setResetting(true)
    try {
      await apiFetch('/api/ab/reset', { method: 'POST' })
      await fetchData()
    } catch (_) {}
    setResetting(false)
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64 text-gray-400">
        Loading A/B comparison data...
      </div>
    )
  }

  if (data?.error) {
    return (
      <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 text-red-400">
        Error: {data.error}
      </div>
    )
  }

  const perSource = data?.per_source || []
  const chartData = perSource.map(s => ({
    name: s.source.length > 20 ? s.source.slice(0, 20) + '...' : s.source,
    'A (Compressed)': s.a_tokens,
    'B (Passthrough)': s.b_tokens,
  }))

  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">A/B Compare<StoryTip story={loading ? null : abCompareStory(data)} testid="abcompare-story" /></h1>}
      actions={
        <button
          onClick={handleReset}
          disabled={resetting}
          className="px-4 py-1.5 bg-red-600 hover:bg-red-500 disabled:opacity-50 text-white rounded text-sm font-medium"
        >
          {resetting ? 'Resetting...' : 'Reset A/B Results'}
        </button>
      }
    >
      {harness ? <QualityHarness /> : null}

      {/* Aggregate stats */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        {[
          { label: 'Tests Run', value: data?.tests?.toLocaleString() || '0' },
          { label: 'A (Compressed) Tokens', value: data?.a_total_tokens?.toLocaleString() || '0', color: 'text-blue-400' },
          { label: 'B (Passthrough) Tokens', value: data?.b_total_tokens?.toLocaleString() || '0', color: 'text-orange-400' },
          { label: 'Overall Savings', value: data?.savings_pct == null ? 'No B runs to compare' : `${data.savings_pct}%`, color: data?.savings_pct > 0 ? 'text-green-400' : 'text-gray-400' },
        ].map(m => (
          <div key={m.label} className="bg-cc-surface rounded-lg border border-cc-border p-4 text-center">
            <div className={`text-2xl font-bold ${m.color || 'text-blue-400'}`}>{m.value}</div>
            <div className="text-xs text-gray-500 mt-1">{m.label}</div>
          </div>
        ))}
      </div>

      {/* Two-column layout */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Left: A (Compressed) */}
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <h3 className="text-gray-200 font-semibold mb-3 flex items-center gap-2">
            <span className="w-3 h-3 rounded-full bg-blue-500 inline-block"></span>
            A (Compressed)
          </h3>
          <div className="text-3xl font-bold text-blue-400 mb-1">
            {data?.a_total_tokens?.toLocaleString() || 0}
          </div>
          <div className="text-xs text-gray-500">total output tokens</div>
          <div className="mt-3 space-y-1">
            {perSource.map(s => (
              <div key={s.source} className="flex justify-between text-sm">
                <span className="text-gray-400 truncate mr-2">{s.source}</span>
                <span className="text-blue-300 font-mono">{s.a_tokens.toLocaleString()}</span>
              </div>
            ))}
            {perSource.length === 0 && <div className="text-gray-600 text-sm">No data yet</div>}
          </div>
        </div>

        {/* Right: B (Passthrough) */}
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <h3 className="text-gray-200 font-semibold mb-3 flex items-center gap-2">
            <span className="w-3 h-3 rounded-full bg-orange-500 inline-block"></span>
            B (Passthrough)
          </h3>
          <div className="text-3xl font-bold text-orange-400 mb-1">
            {data?.b_total_tokens?.toLocaleString() || 0}
          </div>
          <div className="text-xs text-gray-500">total output tokens</div>
          <div className="mt-3 space-y-1">
            {perSource.map(s => (
              <div key={s.source} className="flex justify-between text-sm">
                <span className="text-gray-400 truncate mr-2">{s.source}</span>
                <span className="text-orange-300 font-mono">{s.b_tokens.toLocaleString()}</span>
              </div>
            ))}
            {perSource.length === 0 && <div className="text-gray-600 text-sm">No data yet</div>}
          </div>
        </div>
      </div>

      {/* Per-source comparison table */}
      {perSource.length > 0 && (
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <h3 className="text-gray-200 font-semibold mb-3">Per-Source Comparison</h3>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-cc-border text-gray-500 text-left">
                  <th className="pb-2 pr-4">Source</th>
                  <th className="pb-2 pr-4 text-right">A Tokens</th>
                  <th className="pb-2 pr-4 text-right">B Tokens</th>
                  <th className="pb-2 text-right">Savings %</th>
                </tr>
              </thead>
              <tbody>
                {perSource.map(s => (
                  <tr key={s.source} className="border-b border-cc-border/50">
                    <td className="py-2 pr-4 text-gray-300">{s.source}</td>
                    <td className="py-2 pr-4 text-right text-blue-300 font-mono">{s.a_tokens.toLocaleString()}</td>
                    <td className="py-2 pr-4 text-right text-orange-300 font-mono">{s.b_tokens.toLocaleString()}</td>
                    <td className={`py-2 text-right font-mono ${s.savings_pct > 0 ? 'text-green-400' : 'text-gray-400'}`}>
                      {s.savings_pct == null ? '—' : `${s.savings_pct}%`}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Bar chart */}
      {chartData.length > 0 && (
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <h3 className="text-gray-200 font-semibold mb-3">Token Comparison by Source</h3>
          <ResponsiveContainer width="100%" height={300}>
            <BarChart data={chartData}>
              <CartesianGrid strokeDasharray="3 3" stroke="#333" />
              <XAxis dataKey="name" tick={{ fill: '#9ca3af', fontSize: 12 }} />
              <YAxis tick={{ fill: '#9ca3af', fontSize: 12 }} />
              <Tooltip
                contentStyle={{ backgroundColor: '#1e1e2e', border: '1px solid #333', borderRadius: '8px' }}
                labelStyle={{ color: '#e5e7eb' }}
              />
              <Legend />
              <Bar isAnimationActive={false} dataKey="A (Compressed)" fill="#3b82f6" radius={[4, 4, 0, 0]} />
              <Bar isAnimationActive={false} dataKey="B (Passthrough)" fill="#f97316" radius={[4, 4, 0, 0]} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </PageFrame>
  )
}
