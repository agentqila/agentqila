import React from 'react'
import Guide from './Guide'
import NoData from './NoData'

const BAR = { ok: 'bg-emerald-400/70', warn: 'bg-amber-400/80', bad: 'bg-red-400/80', none: 'bg-white/20' }
const WORD = { ok: 'text-emerald-300', warn: 'text-amber-300', bad: 'text-red-300', none: 'text-gray-400' }

/* Access review, cost forecast and SLO tiles. Props: grants (number|null: grants on the node the viewer may list; null =
   not allowed or unread); forecast (ds/homeParts forecastTile result); budgetsTo, grantsTo, latencyTo (links); isAdmin
   (the budget and grant actions need it). A tile whose data the backend does not record keeps its place and says
   'No data available' with why (ds/noData). */
export default function MiniTiles({ grants, forecast, budgetsTo = '/admin/budgets', grantsTo = '/admin/grants', latencyTo = '/', isAdmin = true }) {
  const f = forecast || { noData: 'mini.forecast', tone: 'none' }
  const denied = { allowed: isAdmin, denyReason: 'Needs the admin role' }
  return (
    <section className="grid grid-cols-1 md:grid-cols-3 gap-3" aria-label="Access review, cost forecast and SLO" data-testid="mini-tiles">
      <div className="glass-card p-4" data-testid="tile-access">
        <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Access review</div>
        <div className="text-xl font-bold mt-1 font-mono text-white">{grants === null || grants === undefined ? '—' : `${grants} grants`}</div>
        <div className="mt-1"><NoData id="mini.access-review" compact reason="when a grant was last used is not recorded" /></div>
        <div className="mt-1.5 h-1.5 rounded bg-white/10" aria-hidden="true" />
        <Guide answers="Who can see what, and who no longer needs it?" watch="grants unused for 60 days" action={{ label: 'Review grants', to: grantsTo }} healthy={false} {...denied} />
      </div>
      <div className="glass-card p-4" data-testid="tile-forecast" data-tone={f.tone}>
        <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Cost forecast</div>
        {f.value ? <div className="text-xl font-bold mt-1 font-mono text-white">{f.value}</div> : <div className="text-xl font-bold mt-1 font-mono text-gray-600">—</div>}
        <div className="flex items-center gap-2 text-[10px] font-mono mt-1"><span className={WORD[f.tone]}>{f.state}</span><span className="text-gray-500">{f.sub}</span></div>
        {f.noData ? <div className="mt-1"><NoData id={f.noData} compact reason={f.value ? 'no budget to compare the forecast with' : 'needs at least 2 days of spend'} /></div> : null}
        <div className="mt-1.5 h-1.5 rounded bg-white/10 overflow-hidden" aria-hidden="true"><div className={`h-full ${BAR[f.tone]}`} style={{ width: `${f.pct || 0}%` }} /></div>
        <Guide answers="Will this month stay inside budget?" watch="forecast above 100% of budget" action={{ label: 'Open Budgets', to: budgetsTo }} healthy={f.tone === 'ok' || f.tone === 'none'} {...denied} />
      </div>
      <div className="glass-card p-4" data-testid="tile-slo">
        <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">SLO status</div>
        <div className="mt-1"><NoData id="mini.slo" compact reason="added latency and an SLO target are not recorded" /></div>
        <div className="mt-1.5 h-1.5 rounded bg-white/10" aria-hidden="true" />
        <Guide answers="Is the proxy fast and available enough?" watch="P95 added latency above 40 ms" action={{ label: 'Open latency charts', to: latencyTo }} healthy={false} />
      </div>
    </section>
  )
}
