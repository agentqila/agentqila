import React from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import StatTile from './StatTile'
import Alert from './Alert'
import useLoad from './useLoad'
import { catalogApi } from '../../workspaceApi'
import { filterHref, nodeFromSearch, stripTiles, tileMark } from '../../ds/registryView'

/* Catalog health: owned, classified, under a policy, used in 30 days, shadow tools. Every figure is Rust's (GET /api/catalog/health,
   cc-catalog usage_registry catalog_health); each tile links to the Browse list filtered to the rows that fail it. A tile with no
   data says "Not recorded" (not 0, not a good tone). Mounted at the top of Actions and on Browse "What my agents use". `base` is
   the Browse path the links open. */
export default function CatalogHealthStrip({ base = '/context-catalog' }) {
  const [params] = useSearchParams()
  const node = nodeFromSearch(`?${params.toString()}`)
  const [{ data, error }] = useLoad(() => catalogApi.health(node), [node])
  const tiles = stripTiles(data)
  if (error && !tiles.length) return <Alert>{error}</Alert>
  if (!tiles.length) return null
  return <section aria-label="Catalog health" data-testid="catalog-health" className="space-y-2">
    <h2 className="cc-text-label uppercase tracking-wider text-gray-400 font-mono">Catalog health</h2>
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
      {tiles.map((t) => <Link key={t.key} to={filterHref(base, t.filter, node)} title={t.title} className="block rounded-lg focus:outline-none focus:ring-2 focus:ring-cyan-400/50"
        aria-label={`${t.label}: ${t.value}${t.sub ? `, ${t.sub}` : ''}. Show the list`}>
        <StatTile testid={`catalog-health-${t.key}`} label={t.label} value={t.value} badge={<span className={`cc-text-meta font-mono ${t.warn ? 'text-amber-300' : 'text-gray-300'}`} aria-hidden="true">{tileMark(t)}</span>} tone={t.recorded ? (t.warn ? 'text-amber-300' : 'text-white') : 'text-gray-400'} sub={t.sub}
          data-recorded={t.recorded ? 'true' : 'false'} /></Link>)}
    </div>
  </section>
}
