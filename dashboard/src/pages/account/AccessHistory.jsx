import { useState } from 'react'
import Alert from '../../components/ds/Alert'
import useLoad from '../../components/ds/useLoad'
import { historyApi } from '../../workspaceApi'
import { EXPORT_LABEL, EXPORT_NAME, historyRows } from '../../ds/accessReviews'

const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1 pr-3 align-top'

// Role and access changes from the audit log (GET /api/account/access-history). Never a secret: the server drops them.
export function AccessHistoryTable({ rows, truncated }) {
  const list = historyRows(rows)
  if (!list.length) return <p className="text-xs text-gray-500" data-testid="history-empty">No recorded changes.</p>
  return (
    <div>
      <table className="w-full text-xs" data-testid="history-table">
        <thead><tr><th className={TH}>When</th><th className={TH}>Who</th><th className={TH}>What</th><th className={TH}>Where</th></tr></thead>
        <tbody>
          {list.map(r => (
            <tr key={r.id} className="border-t border-white/5">
              <td className={`${TD} text-gray-400 whitespace-nowrap`}>{String(r.when || '').slice(0, 16).replace('T', ' ')}</td>
              <td className={`${TD} font-mono text-gray-300`}>{r.actor}</td>
              <td className={`${TD} text-gray-200`}>{r.label}{r.stage === 'requested' ? <span className="text-gray-600"> (requested)</span> : null}
                {r.subject ? <span className="text-gray-400"> · {r.subject}</span> : null}
                {r.change ? <span className="text-gray-400"> · {r.change}</span> : null}
                {r.summary ? <div className="text-gray-600 font-mono">{r.summary}</div> : null}
              </td>
              <td className={`${TD} text-gray-400`}>{r.node}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {truncated ? <p className="cc-text-meta text-gray-500">Older changes exist; narrow the search to see them.</p> : null}
    </div>
  )
}

export function AccessHistorySection({ principal }) {
  const [{ data, loading, error }] = useLoad(() => historyApi.history(principal, 50), [principal])
  return (
    <section className="space-y-1 mt-5 text-xs" data-testid="access-history">
      <h3 className="text-sm font-bold text-gray-200">Access history</h3>
      {error ? <Alert>{error}</Alert> : null}
      {loading && !data ? <p className="text-gray-500" role="status">Loading…</p> : null}
      {data ? <AccessHistoryTable rows={data.rows} truncated={data.truncated} /> : null}
    </section>
  )
}

// A download is a Blob, not JSON: fetched with the page's credentials, then saved.
export function ExportAccessButton() {
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const go = async () => {
    setBusy(true); setNote('')
    try {
      const blob = await historyApi.exportCsv()
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url; a.download = EXPORT_NAME; a.click(); URL.revokeObjectURL(url)
      setNote('Exported')
    } catch (e) { setNote(e && e.message ? `Export failed: ${e.message}` : 'Export failed') } finally { setBusy(false) }
  }
  return (
    <span>
      <button type="button" className="px-2 py-0.5 rounded bg-white/5 border border-white/15 cc-text-label font-mono text-gray-300 hover:bg-white/10 disabled:opacity-40"
        disabled={busy} onClick={go} data-testid="export-access">{EXPORT_LABEL}</button>
      {note ? <span className="ml-2 cc-text-meta text-gray-500" role="status">{note}</span> : null}
    </span>
  )
}
