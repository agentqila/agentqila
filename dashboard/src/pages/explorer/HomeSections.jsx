import React from 'react'
import { Link } from 'react-router-dom'
import Guide from '../../components/ds/Guide'
import InfoTip from '../../components/ds/InfoTip'
import ShowMore from '../../components/ds/ShowMore'
import NoData from '../../components/ds/NoData'
import { TrendTile } from '../../components/ds/Trend'
import { fmtWhen } from '../../runsShared'
import { guardView } from '../../ds/levelHome'
import { QualityRows, AgenticTrends } from '../../components/ds/AgenticRows'

/* Sections of the level homes (organization, catalog, namespace) that the wireframe shows. Each takes real figures where
   the backend has them and otherwise keeps its layout and says 'No data available' with why and what would enable it
   (ds/noData). Pure presentation: the numbers are built in ds/homeParts.js and ds/levelHome.js. */

const TONE_BAR = { ok: 'bg-cyan-400/60', warn: 'bg-amber-400/80', bad: 'bg-red-400/80' }
const Card = ({ label, title, sub, right, children, testid }) => (
  <section className="glass-card p-3" aria-label={label || title} data-testid={testid}>
    <div className="flex flex-wrap items-baseline justify-between gap-2 mb-1">
      <h3 className="text-sm font-bold text-white">{title} {sub ? <span className="cc-text-label font-mono font-normal text-gray-500">{sub}</span> : null}</h3>
      {right}
    </div>
    {children}
  </section>
)

/** The one-line summary under the title: a dot (with a word for screen readers), then sentence segments. */
export function HomeBanner({ segments, tone = 'ok' }) {
  const dot = { ok: 'bg-emerald-400', warn: 'bg-amber-400', bad: 'bg-red-500' }[tone] || 'bg-gray-400'
  const word = { ok: 'Healthy', warn: 'Needs a look', bad: 'Needs action' }[tone]
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm text-gray-200" data-testid="home-banner">
      <span aria-hidden="true" className={`inline-block w-2.5 h-2.5 rounded-full shrink-0 ${dot}`} />
      <span className="sr-only">{word}</span>
      <span>{segments.map((s, i) => (s.strong ? <strong key={i} className="text-white">{s.text}</strong> : <React.Fragment key={i}>{s.text}</React.Fragment>))}</span>
    </div>
  )
}

export function BudgetPanel({ rows, budgetsTo = '/admin/budgets', isAdmin = true }) {
  return (
    <Card title="Budget against spend" testid="home-budget-panel">
      <Guide answers="Will this level stay inside budget?" watch="forecast above 100%" healthy={!rows.some(r => r.tone === 'bad')} action={{ label: 'Set a budget', to: budgetsTo }} allowed={isAdmin} denyReason="Needs the admin role" />
      <div className="space-y-3 mt-2">
        {rows.map(r => (
          <div key={r.label}>
            <div className="flex justify-between text-xs font-mono"><span className="text-gray-400">{r.label}</span><span className="text-gray-200">{r.value}</span></div>
            <div className="mt-1 h-1.5 rounded bg-white/10 overflow-hidden" aria-hidden="true">{r.pct !== null ? <div className={`h-full ${TONE_BAR[r.tone] || TONE_BAR.ok}`} style={{ width: `${r.pct}%` }} /> : null}</div>
            <div className="cc-text-label font-mono text-gray-500 mt-0.5">{r.note}</div>
          </div>
        ))}
      </div>
    </Card>
  )
}

export function GrantsPanel({ levels, manageTo, expiring }) {
  return (
    <Card title="Grants on this level" right={levels ? <Link to={manageTo} className="cc-text-label font-mono text-cyan-300 hover:underline">Manage →</Link> : null} testid="home-grants-panel">
      <Guide answers="Who can reach this level?" watch="manage grants held by many people" healthy={!levels || (levels[0] && levels[0].count <= 3)} action={{ label: 'Review grants', to: manageTo }} allowed={!!levels} denyReason="Needs the manage privilege on this level" />
      {!levels ? <div className="text-xs font-mono text-gray-500 mt-2">Needs the manage privilege to list who has access.</div> : (
        <>
          <ul className="divide-y divide-white/5 text-xs font-mono mt-1">
            {levels.map(l => <li key={l.level} className="py-1 flex gap-3"><span className="w-16 text-gray-300">{l.level}</span><span className="w-8 text-right text-gray-100">{l.count}</span><span className="text-gray-500">{l.who}</span></li>)}
          </ul>
          <p className="cc-text-label font-mono text-gray-500 mt-1"><InfoTip label="Order of reach of the grant levels">Order of reach: browse, read, content, manage.</InfoTip>{expiring === null ? '' : ` ${expiring} grant${expiring === 1 ? '' : 's'} expire this week.`}</p>
        </>
      )}
    </Card>
  )
}

export function TaggedPanel() {
  return (
    <Card title="Tagged assets" sub="owner and data class per asset" testid="home-tagged">
      <Guide answers="Are assets tagged so policies can use the tags?" watch="under 90% tagged" healthy={false} action={{ label: 'Tag assets', to: '/admin/namespaces' }} perm="manage" />
      <div className="mt-2 space-y-1 text-xs font-mono" aria-label="Asset types">
        {['Tools', 'MCP servers', 'Skills', 'Agents', 'Datasets'].map(t => (
          <div key={t} className="flex items-center gap-3"><span className="w-24 text-gray-400">{t}</span><span className="flex-1 h-1.5 rounded bg-white/10" aria-hidden="true" /><span className="text-gray-600">—</span></div>
        ))}
      </div>
      <NoData id="home.tagged" className="mt-2" />
    </Card>
  )
}

export function AuditPanel({ rows, error, auditTo = '/admin/audit' }) {
  return (
    <Card title="Audit highlights" right={<Link to={auditTo} className="cc-text-label font-mono text-cyan-300 hover:underline">Full audit →</Link>} testid="home-audit">
      <Guide answers="What changed or was denied lately?" watch="denied calls or untagged assets" healthy={false} action={{ label: 'Open full audit', to: auditTo }} />
      {error ? <div className="text-xs font-mono text-gray-500 mt-2">Needs the audit privilege: {error}</div> : !rows ? <div className="text-xs font-mono text-cyan-400 animate-pulse mt-2">Loading…</div> : !rows.length ? <div className="text-xs font-mono text-gray-500 mt-2">No changes recorded yet.</div> : (
        <ShowMore items={rows} limit={5} noun="change" className="divide-y divide-white/5 text-xs font-mono mt-1"
          render={r => <li key={r.id} className="py-1 flex flex-wrap gap-x-3"><span className="w-28 text-gray-500">{fmtWhen(r.when)}</span><span className="flex-1 text-gray-200 break-words">{r.text}</span><span className="px-1.5 rounded border border-white/15 cc-text-label text-gray-300">{r.kind}</span></li>} />
      )}
      <NoData id="home.audit-kind" compact className="block mt-1" />
    </Card>
  )
}

/* ---- namespace home ---- */
export function AgentsSection() {
  return (
    <Card title="Agents and their runs" sub="last 7 days" testid="home-agents">
      <Guide answers="Which agents are running and what do they cost?" watch="a Paused or Warning agent" healthy={false} action={{ label: 'Open Runs', to: '/runs' }} />
      <table className="w-full text-xs font-mono mt-1"><thead><tr className="text-left text-gray-500 cc-text-label uppercase"><th className="font-normal pb-1">Agent</th><th className="font-normal pb-1">Runs</th><th className="font-normal pb-1">Spend</th><th className="font-normal pb-1">Latest run</th><th className="font-normal pb-1">State</th></tr></thead></table>
      <NoData id="home.agents-table" className="mt-1" />
    </Card>
  )
}

const LEVELS = ['none', 'low', 'medium', 'high', 'highest']
export function ActivitySection() {
  return (
    <Card title="Agent activity, last 24 hours" right={<Link to="/runs/heatmap" className="cc-text-label font-mono text-cyan-300 hover:underline">Open full heatmap →</Link>} testid="home-activity">
      <Guide answers="When is each agent active?" watch="a burst at an odd hour" healthy={false} action={{ label: 'Open full heatmap', to: '/runs/heatmap' }} />
      <div className="flex flex-wrap items-center gap-x-3 cc-text-label font-mono text-gray-500 mt-1" aria-label="Level legend">Level {LEVELS.map((l, n) => <span key={l}>{n} {l}</span>)}</div>
      <NoData id="home.agent-activity" className="mt-1" />
    </Card>
  )
}

export function ToolsSection() {
  return (
    <Card title="Tool and MCP usage" sub="calls, last 7 days" testid="home-tools">
      <Guide answers="Which tools do agents use, and which are denied?" watch="denied calls or a tool new this week" healthy={false} action={{ label: 'Review grants', to: '/admin/grants' }} />
      <NoData id="home.tool-usage" className="mt-1" />
    </Card>
  )
}

export function QualitySection({ namespace = '' }) {
  return (
    <Card title="Quality score" testid="home-quality">
      <Guide answers="Are answers good enough?" watch="below 85 or falling" healthy={false} action={{ label: 'Open evaluation', to: '/quality/results' }} />
      <QualityRows namespace={namespace} />
      <p className="cc-text-label font-mono text-gray-500 mt-2">Judged rows need Settings &gt; Evaluation set to content. <Link to="/settings/evaluation" className="text-cyan-300 hover:underline">Open settings</Link></p>
    </Card>
  )
}

export function NamespaceTrends({ namespace = '' }) {
  return (
    <section className="space-y-2" aria-label="Trends" data-testid="home-trends">
      <h2 className="text-sm font-bold text-white">Trends <span className="cc-text-label font-mono font-normal text-gray-500">last 7 days against the 7 days before</span></h2>
      <Guide answers="Which trend is moving the wrong way?" watch="any tile marked Worsening" healthy={false} action={{ label: 'Open Runs', to: '/runs' }} />
      <AgenticTrends namespace={namespace} />
    </section>
  )
}

/* ---- organization (account) home ---- */
export function A2ASection() {
  return (
    <Card title="Cross-org agent to agent" sub="last 7 days" testid="home-a2a">
      <Guide answers="Who calls whom across orgs?" watch="denied calls or a new pair" healthy={false} action={{ label: 'Review sharing agreements', to: '/account/agents/a2a' }} perm="manage" />
      <NoData id="home.a2a" className="mt-1" />
      <p className="cc-text-label font-mono text-gray-500 mt-1">Sharing agreements <InfoTip label="Who can call across orgs">Only pairs with a sharing agreement can call. Denied calls are counted, never silent.</InfoTip></p>
    </Card>
  )
}

export function BreachesSection({ guard }) {
  const g = guardView(guard)
  return (
    <Card title="Policy breaches, whole account" sub="guard rules, last 7 days, runs of every org" testid="home-breaches">
      <Guide answers="Which policies are being broken?" watch="Critical breaches" healthy={!!g && g.rules.length === 0} action={{ label: 'Open guard rule', to: '/guard' }} />
      <table className="w-full text-xs font-mono mt-1"><thead><tr className="text-left text-gray-500 cc-text-label uppercase"><th className="font-normal pb-1">Policy</th><th className="font-normal pb-1">Breaches</th><th className="font-normal pb-1">Runs</th><th className="font-normal pb-1">Severity</th></tr></thead>
        <tbody>
          {g ? g.rules.map(r => (
            <tr key={`${r.kind}-${r.action}`} className="border-t border-white/5" data-testid="breach-row">
              <td className="py-1 text-gray-200">{r.kind}</td><td>{r.count}</td>
              <td>{r.url ? <Link to={r.url} className="text-cyan-300 hover:underline">{r.runs} {r.runs === 1 ? 'run' : 'runs'}</Link> : r.runs}</td>
              <td className={r.action === 'block' ? 'text-red-300' : 'text-amber-300'}>{r.severity}</td>
            </tr>
          )) : null}
        </tbody></table>
      {!g ? <div className="text-xs font-mono text-gray-500 mt-1" data-testid="breaches-unavailable">Guard figures could not be read for this level.</div>
        : !g.rules.length ? <div className="text-xs font-mono text-gray-500 mt-1">No guard warnings or blocks on these runs in the last 7 days.</div> : null}
      <p className="cc-text-label font-mono text-gray-500 mt-1">How counted <InfoTip label="How breaches are counted">Counted from guard firings on root runs; an event with no run is not in any level. Each count opens its runs.</InfoTip></p>
    </Card>
  )
}

export function AccessSection({ tokens, tokensError }) {
  const active = Array.isArray(tokens) ? tokens.length : null
  return (
    <div className="grid grid-cols-1 md:grid-cols-2 gap-3" data-testid="home-access">
      <Card title="Seats" testid="home-seats"><div className="h-1.5 rounded bg-white/10 mt-1" aria-hidden="true" /><NoData id="home.seats" className="mt-2" /></Card>
      <Card title="API tokens" sub={active === null ? '' : `${active} active`} testid="home-tokens">
        <div className="h-1.5 rounded bg-white/10 mt-1" aria-hidden="true" />
        {tokensError ? <div className="text-xs font-mono text-gray-500 mt-2">Could not load: {tokensError}</div> : null}
        <NoData id="home.token-age" className="mt-2" />
      </Card>
    </div>
  )
}
