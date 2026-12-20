import { useState, useEffect, useMemo } from 'react'
import { apiFetch } from '../api'
import PageFrame from '../components/ds/PageFrame'

const PAGE_SIZE = 50

export default function Dictionary() {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(0)

  const fetchData = async (q = '') => {
    setLoading(true)
    try {
      const res = await apiFetch(`/api/dictionary?search=${encodeURIComponent(q)}`)
      const json = await res.json()
      setData(json)
    } catch (e) {
      setData({ error: e.message, entries: [] })
    }
    setLoading(false)
  }

  useEffect(() => { fetchData() }, [])

  const handleSearch = (e) => {
    const q = e.target.value
    setSearch(q)
    setPage(0)
    fetchData(q)
  }

  const entries = data?.entries || []
  const totalPages = Math.ceil(entries.length / PAGE_SIZE)
  const pageEntries = entries.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE)

  const stats = useMemo(() => {
    if (!entries.length) return { total: 0, avgSaved: 0, topDomain: '-' }
    const avgSaved = Math.round(entries.reduce((s, e) => s + e.chars_saved, 0) / entries.length)
    // Estimate domain from verbose phrases
    const domains = {}
    entries.forEach(e => {
      const words = e.verbose.toLowerCase().split(/\s+/)
      const key = words.length > 1 ? words[0] : 'general'
      domains[key] = (domains[key] || 0) + 1
    })
    const topDomain = Object.entries(domains).sort((a, b) => b[1] - a[1])[0]?.[0] || '-'
    return { total: entries.length, avgSaved, topDomain }
  }, [entries])

  return (
    <PageFrame heading={
      <h1 className="text-lg font-bold text-white">
        Compression Dictionary {data?.count != null ? `\u2014 ${data.count} entries` : ''}
      </h1>
    }>

      {data?.error && (
        <div className="bg-yellow-500/10 border border-yellow-500/30 rounded-lg p-3 text-yellow-400 text-sm">
          {data.error}
        </div>
      )}

      {/* Stats bar */}
      <div className="grid grid-cols-3 gap-3">
        {[
          { label: 'Total Entries', value: stats.total.toLocaleString() },
          { label: 'Avg Chars Saved', value: stats.avgSaved.toLocaleString() },
          { label: 'Top Domain', value: stats.topDomain },
        ].map(m => (
          <div key={m.label} className="bg-cc-surface rounded-lg border border-cc-border p-3 text-center">
            <div className="text-lg font-bold text-blue-400">{m.value}</div>
            <div className="text-xs text-gray-500">{m.label}</div>
          </div>
        ))}
      </div>

      {/* Search */}
      <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
        <input
          type="text"
          value={search}
          onChange={handleSearch}
          placeholder="Search dictionary entries..."
          className="w-full bg-black/30 border border-cc-border rounded px-3 py-2 text-sm text-gray-200 placeholder-gray-600"
        />
      </div>

      {/* Table */}
      <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
        {loading ? (
          <div className="text-gray-400 text-center py-8">Loading dictionary...</div>
        ) : pageEntries.length === 0 ? (
          <div className="text-gray-500 text-center py-8">No entries found</div>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-cc-border text-gray-500 text-left">
                    <th className="pb-2 pr-4">Verbose Phrase</th>
                    <th className="pb-2 pr-4">Compact Form</th>
                    <th className="pb-2 text-right">Chars Saved</th>
                  </tr>
                </thead>
                <tbody>
                  {pageEntries.map((entry, i) => (
                    <tr key={`${entry.verbose}-${i}`} className="border-b border-cc-border/50">
                      <td className="py-2 pr-4 text-gray-300 font-mono text-xs">{entry.verbose}</td>
                      <td className="py-2 pr-4 text-blue-300 font-mono text-xs">{entry.compact}</td>
                      <td className="py-2 text-right text-green-400 font-mono">{entry.chars_saved}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {/* Pagination */}
            {totalPages > 1 && (
              <div className="flex items-center justify-between mt-4 pt-3 border-t border-cc-border">
                <span className="text-xs text-gray-500">
                  Showing {page * PAGE_SIZE + 1}-{Math.min((page + 1) * PAGE_SIZE, entries.length)} of {entries.length}
                </span>
                <div className="flex gap-1">
                  <button
                    onClick={() => setPage(p => Math.max(0, p - 1))}
                    disabled={page === 0}
                    className="px-3 py-1 bg-gray-700 hover:bg-gray-600 disabled:opacity-30 text-gray-300 rounded text-xs"
                  >
                    Prev
                  </button>
                  <span className="px-3 py-1 text-gray-400 text-xs">
                    {page + 1} / {totalPages}
                  </span>
                  <button
                    onClick={() => setPage(p => Math.min(totalPages - 1, p + 1))}
                    disabled={page >= totalPages - 1}
                    className="px-3 py-1 bg-gray-700 hover:bg-gray-600 disabled:opacity-30 text-gray-300 rounded text-xs"
                  >
                    Next
                  </button>
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </PageFrame>
  )
}
