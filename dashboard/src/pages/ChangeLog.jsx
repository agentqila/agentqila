import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import DataTable from '../components/ds/DataTable'
import InfoTip from '../components/ds/InfoTip'
import StatTile from '../components/ds/StatTile'
import useLoad from '../components/ds/useLoad'
import { NoData, NoCell, Pill, Section, DisabledAction, Seg, useIsAdmin, MANAGE_REASON } from '../components/ds/Wf'
import { apiFetch } from '../api'
import { useStore } from '../store'
import { CHANGE_TYPES, changeRows } from '../ds/auditLog'
import PageFrame from '../components/ds/PageFrame'

const NEEDS_AUDIT = 'Needs the audit privilege (admin role)'
const TYPE_LABEL = Object.fromEntries(CHANGE_TYPES.map(t => [t.value, t.label]))
const SHOWN = 20
const short = v => { const s = typeof v === 'string' ? v : JSON.stringify(v); return s.length > 80 ? `${s.slice(0, 77)}...` : s }

// One change in the wireframe's card: number, title, type, rollout, who and when, diff, effect on metrics, next steps.
function ChangeCard({ n, c, canRoll, rollWhy }) {
  return (
    <div className="rounded-lg border border-white/10 p-3 space-y-1.5" data-testid="change-card">
      <div className="flex items-center gap-2 flex-wrap text-xs font-mono">
        <span className="px-1.5 rounded bg-white/10 text-gray-200" title="Marker number on the trend charts">{n}</span>
        <span className="text-white">{c.summary}</span>
        <Pill>{TYPE_LABEL[c.type] || c.type}</Pill>
        {c.decision ? <Pill tone={c.decision.label === 'Applied' ? 'ok' : 'bad'}>{c.decision.label}</Pill> : null}
        <NoCell id="chg.rollout" label="rollout: not recorded" />
        <span className="text-gray-500">{c.actor || 'unknown'} · {c.timestamp ? new Date(c.timestamp).toLocaleString() : ''}</span>
      </div>
      <div className="text-[11px] font-mono text-gray-400" data-testid="change-diff">
        Diff: {c.diff ? `${c.diff.old == null ? 'none' : short(c.diff.old)} → ${c.diff.new == null ? 'removed' : short(c.diff.new)}` : <NoCell id="chg.diff" label="not recorded for this change" />}
      </div>
      <div className="text-[11px] font-mono text-gray-400">Effect on the numbers: <NoCell id="chg.diff" label="No data available" /></div>
      <div className="flex gap-3 flex-wrap items-center text-xs font-mono">
        <Link to="/quality/results" className="text-cyan-300 hover:underline">Compare before/after →</Link>
        <Link to="/quality/results?mode=experiment" className="text-cyan-300 hover:underline">Test a fix →</Link>
        <DisabledAction label="Roll back" reason={canRoll ? 'Rolling back a change is not available' : rollWhy} planned={canRoll} danger />
      </div>
    </div>
  )
}

// Change log: rule, policy, grant, budget and access changes from the audit log (GET /api/audit). Before/after is shown
// only where the row records it; no roll back (no endpoint exists).
export default function ChangeLog() {
  const isAdmin = useStore(s => s.user?.role === 'admin')
  const [type, setType] = useState('')
  const [{ data, loading, error }] = useLoad(async () => {
    if (!isAdmin) throw new Error(NEEDS_AUDIT)
    const r = await apiFetch('/api/audit?limit=500')
    if (!r.ok) throw new Error(r.status === 403 ? NEEDS_AUDIT : `HTTP ${r.status}`)
    const d = await r.json()
    return Array.isArray(d) ? d : []
  }, [isAdmin])
  const all = useMemo(() => changeRows(data).map(r => ({ ...r, type_label: TYPE_LABEL[r.type], result: r.decision ? r.decision.label : '—' })), [data])
  const rows = useMemo(() => all.filter(r => !type || r.type === type), [all, type])
  const denied = all.filter(r => r.result === 'Denied').length
  const count = t => all.filter(r => r.type === t).length
  const canRoll = useIsAdmin()
  return (
    <div className="space-y-4" data-testid="change-log">
      <PageFrame
        heading={<h1 className="text-lg font-bold text-white">Change log</h1>}
        about={<>What changed and what it did <InfoTip label="What the change log covers">Every rule, policy, prompt, grant, budget and release change, and what it did to the numbers. The numbers are the markers on the trend charts.</InfoTip></>}
      />
      {error ? (
        <p className="text-xs text-gray-500 font-mono" data-testid="changes-denied">The change log is unavailable: {error}</p>
      ) : (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <StatTile label="Changes" value={loading ? '…' : all.length.toLocaleString()} sub="in the last 500 audit rows"
              guide={{ answers: 'How many setting changes were recorded.', watch: 'Bursts outside working hours.' }} />
            <StatTile label="Rules and policy" value={loading ? '…' : (count('rule') + count('policy')).toLocaleString()}
              guide={{ answers: 'Changes to what is blocked or allowed.', watch: 'A rule changed by someone unexpected.' }} />
            <StatTile label="Grants and budgets" value={loading ? '…' : (count('grant') + count('budget')).toLocaleString()}
              guide={{ answers: 'Who gained access, and spend limits changed.', watch: 'Access widened or a limit removed.' }} />
            <StatTile label="Denied" value={loading ? '…' : denied.toLocaleString()} sub="changes that were refused"
              guide={{ answers: 'Attempts that were not allowed.', watch: 'Repeated refusals by one person.', healthy: denied === 0 }} />
          </div>
          <Section title="Changes" testid="change-cards"
            right={<Seg label="Type" value={type} onChange={setType} options={[{ id: '', label: `All (${all.length})` }, ...CHANGE_TYPES.map(t => ({ id: t.value, label: `${t.label} (${count(t.value)})` }))]} />}
            guide={{ answers: 'What changed, and did it help or hurt?', watch: 'a change followed by a worsening metric', action: { label: 'Compare before and after', to: '/quality/results' } }}>
            {loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading changes…</div> : !rows.length ? <div className="text-xs text-gray-500 font-mono">No changes recorded{type ? ' of this type' : ''}.</div>
              : rows.slice(0, SHOWN).map((c, i) => <ChangeCard key={c.id} n={i + 1} c={c} canRoll={canRoll} rollWhy={MANAGE_REASON} />)}
            {rows.length > SHOWN ? <div className="text-[10px] font-mono text-gray-600">Showing the newest {SHOWN} of {rows.length}; all are in the table below.</div> : null}
            <NoData id="chg.diff" compact /><NoData id="chg.rollback" compact />
            <div className="text-[10px] font-mono text-gray-600">Roll back <InfoTip label="Why roll back may be disabled">Roll back needs the manage privilege; without it the button is disabled with that reason. It would ask first: "Roll back this change? It returns to the previous version for everyone."</InfoTip></div>
          </Section>
          <DataTable rows={rows} loading={loading} rowKey="id" columns={[
            { key: 'timestamp', label: 'When', sortable: true, render: a => a.timestamp ? new Date(a.timestamp).toLocaleString() : '' },
            { key: 'actor', label: 'Who', sortable: true },
            { key: 'type_label', label: 'Type', sortable: true },
            { key: 'summary', label: 'Change', render: a => <span className="font-mono">{a.summary}</span> },
            { key: 'result', label: 'Result', sortable: true }]}
            search={{ placeholder: 'Search who, what…', fields: ['actor', 'summary', 'type_label'] }}
            defaultSort={{ key: 'timestamp', dir: 'desc' }} empty={{ title: 'No changes recorded yet' }} />
          <p className="text-[10px] font-mono text-gray-500">Before and after values <InfoTip label="Where before and after values appear">Before and after values appear where the change recorded them (budgets, quotas, runtime).</InfoTip> Rollback is not available.</p>
        </>
      )}
    </div>
  )
}
