import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../api'
import Alert from '../components/ds/Alert'
import EmptyState from '../components/ds/EmptyState'
import StatTile from '../components/ds/StatTile'
import LoadingSkeleton from '../components/LoadingSkeleton'
import PageFrame from '../components/ds/PageFrame'
import { DEFAULT_SINCE, enforceTarget, failureWords, headlineTiles, listOf, periodLine, sinceChoices } from '../ds/pilotReportView'

// Pilot value report (Govern): what a team that ran in observe mode can show before switching to enforce. The Rust core
// (cc-catalog report) computes every figure; this page words them. "Switch to enforce" only LINKS to the existing per-namespace
// control: this page never changes a mode. Counts and tool names only: no prompt, response or secret is ever in the report.

const FIELD = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'
const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10'

async function getJson(path) {
  try {
    const r = await apiFetch(path, { keepSession: true })
    let data = {}
    try { data = await r.json() } catch { data = {} }
    return { status: r.status, data }
  } catch {
    return { status: 0, data: { error: 'request_failed' } }
  }
}

function Table({ title, fig, cols, testid }) {
  const v = listOf(fig)
  return (
    <section className="glass-card p-4" data-testid={testid}>
      <h2 className="text-sm font-bold text-white mb-2">{title}</h2>
      {v.reason ? <p className="text-xs text-gray-400" data-testid={`${testid}-unavailable`}>Unavailable ({v.reason}).</p>
        : v.empty ? <p className="text-xs text-gray-400">None recorded in this period.</p>
        : (
          <table className="w-full text-xs font-mono">
            <thead><tr className="text-left text-gray-400">{cols.map(c => <th key={c.k} className="py-1 pr-3 font-normal">{c.label}</th>)}</tr></thead>
            <tbody>{v.rows.map((row, i) => <tr key={i} className="border-t border-white/5">{cols.map(c => <td key={c.k} className="py-1 pr-3 text-gray-200 break-all">{String(row[c.k])}</td>)}</tr>)}</tbody>
          </table>
        )}
    </section>
  )
}

/** The report body: the same view for the live page and for the route fixture in the tests. */
export function PilotReportView({ report, since, onSince }) {
  const target = enforceTarget(report)
  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white">Pilot value report</h1>}
      about="What your pilot saved and would have refused, from what this install recorded in observe mode. Counts and tool names only."
      chips={<span className="cc-text-meta font-mono text-gray-300" data-testid="pilot-period">{periodLine(report)}</span>}
      actions={(
        <label className="flex items-center gap-2 cc-text-meta text-gray-300">Window
          <select className={FIELD} value={since} onChange={e => onSince && onSince(e.target.value)} data-testid="pilot-since">
            {sinceChoices(report).map(c => <option key={c} value={c}>{c}</option>)}
          </select>
        </label>
      )}
    >
      <div className="grid gap-3 grid-cols-1 sm:grid-cols-2 lg:grid-cols-4" data-testid="pilot-headlines">
        {headlineTiles(report).map(t => <StatTile key={t.key} testid={`pilot-${t.key}`} label={t.label} value={t.text} sub={t.note} tone={t.available ? 'text-white' : 'text-gray-400'} />)}
      </div>
      <div className="grid gap-3 grid-cols-1 lg:grid-cols-2 mt-3">
        <Table title="Top tools" fig={report.top_tools} testid="pilot-tools" cols={[{ k: 'tool', label: 'Tool' }, { k: 'calls', label: 'Calls' }, { k: 'would_deny', label: 'Would be denied' }]} />
        <Table title="MCP servers" fig={report.mcp_servers} testid="pilot-servers" cols={[{ k: 'server', label: 'Server' }, { k: 'calls', label: 'Calls' }, { k: 'tools', label: 'Tools' }]} />
      </div>
      <section className="glass-card p-4 mt-3" data-testid="pilot-enforce">
        <h2 className="text-sm font-bold text-white mb-1">Ready to enforce?</h2>
        <p className="text-xs text-gray-300 mb-2">This report changes nothing. {target.note}. Review the would-be denials first.</p>
        <Link to={target.to} className={BTN} data-testid="pilot-switch-enforce">Switch to enforce</Link>
      </section>
      <p className="mt-3 text-xs text-gray-400" data-testid="pilot-cli">The same report: <code>aq report pilot --since {since} --format md</code></p>
    </PageFrame>
  )
}

export default function PilotReport() {
  const [since, setSince] = useState(DEFAULT_SINCE)
  const [state, setState] = useState({ loading: true, error: null, report: null })
  const load = useCallback(() => {
    setState(s => ({ ...s, loading: true, error: null }))
    return getJson(`/api/reports/pilot?since=${encodeURIComponent(since)}`).then(r => {
      if (r.status === 200 && r.data && r.data.tokens_saved) setState({ loading: false, error: null, report: r.data })
      else setState({ loading: false, error: failureWords(r.status, r.data), report: null })
    })
  }, [since])
  useEffect(() => { load() }, [load])
  if (state.loading && !state.report) return <LoadingSkeleton />
  if (state.error) {
    return (
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Pilot value report</h1>}>
        <Alert tone="warn" testid="pilot-failure">{state.error}</Alert>
        <button className={`mt-2 ${BTN}`} onClick={load}>Retry</button>
      </PageFrame>
    )
  }
  if (!state.report) return <EmptyState title="No report" />
  return <PilotReportView report={state.report} since={since} onSince={setSince} />
}
