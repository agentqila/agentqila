import { Badge } from './fields'
import { IN_FORCE_NOTE } from '../../../ds/modelConnections'

/** One role: the model in force today, the setting that decided it, what it may see, cost, fallback, status, Recommended, Explain, and any stored binding. */
export function RoleCard({ card, onBind }) {
  const c = card
  return (
    <li className="glass-card p-4 space-y-2" data-testid={`role-card-${c.id}`}>
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <h3 className="text-sm font-bold text-white flex items-center gap-2 flex-wrap">{c.label}
          <Badge tone={c.status.tone} testid={`role-status-${c.id}`}>{c.status.text}</Badge>
          {c.badge ? <Badge tone={c.badge.tone} title={c.badge.reason} testid={`role-badge-${c.id}`}>{c.badge.text}</Badge> : null}
          {c.defaultOff ? <Badge tone="plain">Off by default</Badge> : null}
        </h3>
        {onBind ? <button type="button" className="px-2 py-1 rounded bg-white/5 border border-white/10 text-gray-200 text-xs hover:bg-white/10" onClick={() => onBind(c.id)} data-testid={`role-bind-${c.id}`}>Bind a model</button> : null}
      </div>
      <p className="text-xs text-gray-400">{c.summary}</p>
      {c.binding ? (
        <dl className="grid grid-cols-[7rem_1fr] gap-x-3 gap-y-1 text-xs text-gray-300">
          <dt className="text-gray-500">Model in force</dt><dd data-testid={`role-model-${c.id}`}>{c.model}{c.connectionName ? <span className="text-gray-500"> on {c.connectionName}</span> : null}</dd>
          <dt className="text-gray-500">Decided by</dt><dd>{c.source}</dd>
          <dt className="text-gray-500">Data class</dt><dd>{c.dataClass || 'unknown'}</dd>
          <dt className="text-gray-500">May be sent</dt><dd>{c.handling}</dd>
          <dt className="text-gray-500">Cost</dt><dd data-testid={`role-cost-${c.id}`}>{c.cost}</dd>
          <dt className="text-gray-500">If it fails</dt><dd>{c.fallback}</dd>
        </dl>
      ) : <p className="text-xs text-gray-300" data-testid={`role-unbound-${c.id}`}>{c.status.detail}</p>}
      {c.binding && c.status.detail ? <p className="text-xs text-amber-200/90">{c.status.detail}</p> : null}
      {c.stored ? <p className="text-xs text-sky-200 rounded border border-sky-500/30 bg-sky-500/[0.07] px-2 py-1.5" data-testid={`role-stored-${c.id}`}>{c.stored.text}</p> : null}
      {c.explain.length ? (
        <details className="text-xs text-gray-300" data-testid={`role-explain-${c.id}`}>
          <summary className="cursor-pointer text-cyan-300 hover:text-cyan-200">Explain</summary>
          <ul className="mt-1 space-y-1 list-disc pl-4">{c.explain.map((l, i) => <li key={i}>{l}</li>)}</ul>
        </details>
      ) : null}
    </li>
  )
}

/** The six role cards under the plain statement of what "in force" means. */
export function RoleCards({ cards, onBind }) {
  return (
    <section className="space-y-2" aria-label="Model roles" data-testid="role-cards">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Model roles</h2>
      <p className="text-xs text-gray-400" data-testid="in-force-note">{IN_FORCE_NOTE}</p>
      <ul className="grid gap-3 md:grid-cols-2">{cards.map(c => <RoleCard key={c.id} card={c} onBind={onBind} />)}</ul>
    </section>
  )
}
