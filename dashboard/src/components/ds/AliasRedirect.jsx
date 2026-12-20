import React from 'react'
import { Navigate, useLocation } from 'react-router-dom'
import { resolveAlias, WIRED_ALIASES } from '../../ds/routeAliases'
import EmptyState from './EmptyState'

/* An old URL that now lives on a tab of a merged page (ds/routeAliases.js): redirect there, keeping the query string and the
   hash, in the unprefixed app and under /w/<workspace>. The old path stays in PAGE_NAMES, so Ctrl+K still finds it. */
export default function AliasRedirect() {
  const { pathname, search, hash } = useLocation()
  const to = resolveAlias(pathname, search, hash, WIRED_ALIASES)
  if (to) return <Navigate to={to} replace />
  return <EmptyState testid="page-moved" title="This page has moved" body={`Nothing is served at ${pathname}.`} action={{ label: 'Overview', to: '/' }} />
}
