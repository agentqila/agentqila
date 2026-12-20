import Alert from '../../components/ds/Alert'
import EmptyState from '../../components/ds/EmptyState'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import { appliesLine, emptyLine, installAction, riskTag, sourceLine, stateChip, tierChip } from '../../ds/communityView'

// Admin console > Extensions > Community: a gallery of items anyone can publish (widgets, dashboard packs, connector presets, extensions,
// judge, rule and compliance packs). The Rust core decides every badge (tier, risk, state); this renders `GET /api/community/catalog`.
// Installing never happens here: "Review and install" opens the same permission review as every extension, and the install posts the
// item's manifest to the existing `/api/extensions/install`. Nothing a community item ships runs in this page.

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const SELECT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'
const TONE = { ok: 'text-emerald-300 border-emerald-500/40', warn: 'text-amber-300 border-amber-500/40', info: 'text-sky-300 border-sky-500/40', off: 'text-gray-400 border-white/15' }

export function Tag({ tone, children, testid, title }) {
  return <span data-testid={testid} title={title} className={`inline-block px-2 py-0.5 rounded-full border cc-text-meta ${TONE[tone] || TONE.off}`}>{children}</span>
}

/** What a reader needs before installing: who, what version, the license, what it applies, the changelog, the revocation. */
export function ItemDetails({ item }) {
  const t = tierChip(item)
  const applies = appliesLine(item)
  return (
    <div className="space-y-2 px-5 pt-4 text-sm text-gray-300" data-testid="community-details">
      <p className="text-xs text-gray-400">
        {item.title} <span className="font-mono">{item.id} {item.version}</span> by {item.publisher && item.publisher.name}. License {item.license}.
      </p>
      <p className="text-xs"><Tag tone={t.tone}>{t.text}</Tag> <span className="text-gray-400">{t.about}</span></p>
      {item.tier_note ? <Alert tone="warn" testid="community-tier-note">{item.tier_note}</Alert> : null}
      {item.revoked ? <Alert tone="error" title="Revoked" testid="community-revoked">{item.revoked.reason}</Alert> : null}
      {applies ? <p className="text-xs text-gray-400">{applies}</p> : null}
      {item.changelog && item.changelog.length ? (
        <ul className="text-xs text-gray-400 list-disc pl-5" aria-label="Changelog">
          {item.changelog.slice(0, 3).map(c => <li key={c.version}>{c.version}{c.date ? ` (${c.date})` : ''}: {c.notes}</li>)}
        </ul>
      ) : null}
      {item.screenshots && item.screenshots.length ? (
        <p className="text-xs text-gray-400">Screenshots: {item.screenshots.map(s => <a key={s.url} className="text-cyan-300 hover:text-cyan-200 mr-2" href={s.url} target="_blank" rel="noopener noreferrer">{s.alt}</a>)}</p>
      ) : null}
    </div>
  )
}

function Card({ item, flags, busy, onReview }) {
  const t = tierChip(item)
  const s = stateChip(item)
  const r = riskTag(item)
  const a = installAction(item, flags)
  return (
    <li className="glass-card p-4 space-y-2 flex flex-col" data-testid={`community-${item.id}`}>
      <div className="flex items-start justify-between gap-2 flex-wrap">
        <h3 className="text-sm font-bold text-white">{item.title}</h3>
        <Tag tone={t.tone} testid="community-tier" title={t.about}>{t.text}</Tag>
      </div>
      <p className="text-xs text-gray-400 grow">{item.summary}</p>
      <div className="flex gap-2 flex-wrap">
        <Tag tone="info" testid="community-kind">{item.kind_label}</Tag>
        <Tag tone={r.tone} testid="community-risk">{r.text}</Tag>
        {s ? <Tag tone={s.tone} testid="community-state">{s.text}</Tag> : null}
      </div>
      <p className="text-xs text-gray-500">{item.publisher && item.publisher.name} · <span className="font-mono">{item.version}</span> · {item.license}</p>
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" className={BTN} disabled={busy || a.disabled} onClick={() => onReview(item)} data-testid="community-review-install" title={a.why || undefined}>{a.label}</button>
        {a.why ? <span className="text-xs text-gray-500" data-testid="community-why">{a.why}</span> : null}
      </div>
    </li>
  )
}

/** The Community tab body, from plain props (the tests render it for each state). */
export function CommunityView({ data, err, filters, busy, onFilter, onRetry, onReview }) {
  const schema = (data && data.schema) || { kinds: [], tiers: [] }
  const f = filters || {}
  return (
    <section className="space-y-3" aria-label="Community catalog" data-testid="community-tab">
      <p className="text-xs text-gray-400">Items published by the project and by anyone else: widgets, dashboard packs, connector presets and extensions. Everything here is untrusted until you review what it asks for; installing does not enable it. Want to publish one? See Build on AgentQila in the docs.</p>
      <div className="flex gap-2 flex-wrap items-center" role="search">
        <label className="text-xs text-gray-300" htmlFor="community-q">Search</label>
        <input id="community-q" type="search" className={`${SELECT} w-56`} value={f.q || ''} onChange={e => onFilter({ ...f, q: e.target.value })} data-testid="community-search" />
        <label className="text-xs text-gray-300" htmlFor="community-kind">Kind</label>
        <select id="community-kind" className={SELECT} value={f.kind || ''} onChange={e => onFilter({ ...f, kind: e.target.value })} data-testid="community-kind-filter">
          <option value="">All kinds</option>
          {schema.kinds.map(k => <option key={k.id} value={k.id}>{k.label}{data && data.counts && data.counts.kind[k.id] ? ` (${data.counts.kind[k.id]})` : ''}</option>)}
        </select>
        <label className="text-xs text-gray-300" htmlFor="community-tier-filter">Trust</label>
        <select id="community-tier-filter" className={SELECT} value={f.tier || ''} onChange={e => onFilter({ ...f, tier: e.target.value })} data-testid="community-tier-filter">
          <option value="">All trust levels</option>
          {schema.tiers.map(t => <option key={t.id} value={t.id}>{t.label}</option>)}
        </select>
      </div>
      {err ? <Alert tone="error" title="Could not load the catalog" testid="community-error" action={<button type="button" className={BTN} onClick={onRetry}>Retry</button>}>{err}</Alert> : null}
      {!data && !err ? <div data-testid="community-loading" aria-busy="true"><LoadingSkeleton rows={3} /></div> : null}
      {data ? <p className="text-xs text-gray-500" data-testid="community-source" role="status">{sourceLine(data)}</p> : null}
      {data && data.revoked_installed && data.revoked_installed.length ? (
        <Alert tone="error" title="Installed and revoked" testid="community-revoked-installed">
          {data.revoked_installed.map(r => `${r.id}: ${r.reason}`).join(' ')} Open the Installed tab and press Stop now.
        </Alert>
      ) : null}
      {data && data.rejected && data.rejected.length ? <p className="text-xs text-amber-300" data-testid="community-rejected">{data.rejected.length} entr{data.rejected.length === 1 ? 'y was' : 'ies were'} left out because they did not pass validation.</p> : null}
      {data && !data.items.length ? <EmptyState title={emptyLine(data, f)} body="Clear the filters, or publish your own item." testid="community-empty" /> : null}
      {data && data.items.length ? <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" aria-label="Community items">{data.items.map(i => <Card key={i.id} item={i} flags={data.flags} busy={busy} onReview={onReview} />)}</ul> : null}
    </section>
  )
}
