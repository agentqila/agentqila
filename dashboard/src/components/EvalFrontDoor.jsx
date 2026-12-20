import { Link } from 'react-router-dom'
import InfoTip from './ds/InfoTip'
import * as o from '../ds/evalOverview'
import { pageWhy } from '../ds/pageWhy'
import Guide from './ds/Guide'
import CopyField from './ds/CopyField'
import EmptyState from './ds/EmptyState'
import { useWsTo } from './ds/useHubBase'

// Offline evaluation > Evaluation: the front door of outcome evaluation. One read (GET /api/eval/overview, counts only) feeds the story
// headline (HubHeadline, in the hub), a "why / what to do" strip with one primary action, a card per existing section with the
// question it answers and its state now, and links to the things the story names. Nothing here is a second copy of a section:
// every card opens the section where it already lives (Datasets, Compare setups, Results, Checks, Production).
// `read` is the hub's useEvalGet('/api/eval/overview'); `base` is the hub path (`/offline-eval`, workspace prefix included).
export default function EvalFrontDoor({ read, base }) {
  const ws = useWsTo()
  const state = o.readState(read)
  const href = (t) => (t.absolute ? ws(t.to) : o.hrefFor(base, t.to))

  if (state === 'loading') return <p className="text-[11px] font-mono text-gray-500" data-testid="eval-front-door-loading" role="status">Reading outcome evaluation</p>
  if (state === 'off') return <EmptyState testid="eval-front-door-off" title="Outcome evaluation is off on this install" body={o.NEEDS_DB} />
  if (state === 'error' || state === 'timeout') {
    return (
      <div className="glass-card p-4 space-y-2" data-testid="eval-front-door-error" role="alert">
        <div className="text-sm text-gray-200">{state === 'timeout' ? 'Reading outcome evaluation took longer than the dashboard allows and was stopped.' : 'Outcome evaluation could not be read.'}</div>
        <div className="text-xs text-gray-500">The sections still work on their own tabs: Datasets, Compare setups, Results and Checks.</div>
        <button type="button" onClick={read.reload} className="px-3 py-1 rounded border border-cyan-400 text-cyan-200 text-xs">Try again</button>
      </div>
    )
  }

  const d = read.data
  const why = pageWhy('/offline-eval/overview')

  if (o.isEmpty(d)) {
    return (
      <section className="glass-card p-4 space-y-3" data-testid="eval-front-door-start" aria-labelledby="eval-start-h">
        <h3 id="eval-start-h" className="text-sm font-bold text-white flex items-center gap-2">Start here: three steps to measure whether your agent answers well{why ? <InfoTip label="Why evaluate">{why.why} {why.when}</InfoTip> : null}</h3>
        <ol className="space-y-3">
          {o.startSteps().map(s => (
            <li key={s.n} className="space-y-1" data-testid={`eval-start-step-${s.n}`}>
              <div className="text-xs text-gray-200"><span className="font-mono text-cyan-300">{s.n}.</span> <strong>{s.title}</strong> <span className="text-gray-400">{s.body}</span></div>
              {s.to ? <Link to={o.hrefFor(base, s.to)} className="text-xs font-mono text-cyan-300 hover:underline">{s.cta} →</Link> : null}
              {s.command ? <CopyField value={s.command} label="Command to run" testid="eval-run-command" /> : null}
            </li>
          ))}
        </ol>
      </section>
    )
  }

  const a = o.nextAction(d)
  const links = o.entityLinks(d)
  return (
    <div className="space-y-4" data-testid="eval-front-door">
      <section className="glass-card p-4 space-y-2" data-testid="eval-front-door-action" aria-labelledby="eval-why-h">
        <h3 id="eval-why-h" className="text-sm font-bold text-white">Why this matters and what to do</h3>
        {why ? <p className="text-xs text-gray-400">{why.why} {why.when}</p> : null}
        {o.notes(d).map(n => <p key={n} className="text-[11px] font-mono text-amber-300" data-testid="eval-front-door-note">{n}</p>)}
        {a.to ? (
          <Guide answers={a.why} watch="Figures here are counts and rates from your stored runs; a dash means unknown, not zero." action={{ label: a.label, to: href(a) }} />
        ) : (
          <div className="space-y-1">
            <div className="text-xs text-gray-200"><strong>{a.label}</strong> <span className="text-gray-400">{a.why}</span></div>
            <CopyField value={a.command} label="Command to run" testid="eval-run-command" />
          </div>
        )}
      </section>

      <section className="space-y-2" aria-labelledby="eval-cards-h" data-testid="eval-front-door-cards">
        <h3 id="eval-cards-h" className="text-sm font-bold text-white">Where each part lives</h3>
        <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3 list-none p-0 m-0">
          {o.cards(d).map(c => (
            <li key={c.id}>
              <Link to={o.hrefFor(base, c.to)} data-testid={`eval-card-${c.id}`} className="block h-full glass-card p-3 space-y-1 hover:border-cyan-400/40 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400">
                <span className="block text-sm font-bold text-white">{c.title} <span aria-hidden="true" className="text-cyan-300">→</span></span>
                <span className="block text-[11px] text-gray-400">{c.question}</span>
                <span className="block text-xs text-gray-200">{c.state}</span>
              </Link>
            </li>
          ))}
        </ul>
      </section>

      {links.length > 0 && (
        <section className="space-y-1" aria-labelledby="eval-links-h" data-testid="eval-front-door-links">
          <h3 id="eval-links-h" className="text-sm font-bold text-white">Named in the summary</h3>
          <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono list-none p-0 m-0">
            {links.map(l => (
              <li key={l.id}><Link to={href(l)} title={l.hint} className="text-cyan-300 hover:underline" data-testid={`eval-link-${l.id}`}>{l.label} →</Link></li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}
