import { useSyncExternalStore } from 'react'
import { Link } from 'react-router-dom'
import { bindTo, emptyWords, getScopeInfo, isWidened, scopeLine, setWidened, subscribe } from '../../ds/catalogScope'

/* The scope line of the Context catalog pages: which level this page is showing ("Showing: Workspace Claude Code · Department General"),
   the counts of that level, a way to widen to the organization (and back), and the honest empty state when the level has no catalog.
   The server derives the level (workspace = bound catalogs, department = its workspaces' bindings, organization = all); this only words it. */
export function ScopeLineView({ info, widened, onWiden, onNarrow, canWiden = true }) {
  if (!info) return null
  const empty = emptyWords(info)
  const c = info.counts || {}
  return (
    <div className="cc-scope-line" data-testid="catalog-scope-line" role="status">
      <span className="cc-scope-now" data-testid="catalog-scope-text">{scopeLine(info)}</span>
      <span className="cc-scope-counts" data-testid="catalog-scope-counts">{c.catalogs || 0} {c.catalogs === 1 ? 'catalog' : 'catalogs'} · {c.namespaces || 0} {c.namespaces === 1 ? 'namespace' : 'namespaces'}</span>
      {info.level !== 'org' && canWiden ? <button type="button" onClick={onWiden} data-testid="catalog-widen">Widen to organization</button> : null}
      {widened && info.level === 'org' ? <button type="button" onClick={onNarrow} data-testid="catalog-narrow">Back to my level</button> : null}
      {empty ? (
        <p className="cc-scope-empty" data-testid="catalog-scope-empty">{empty} <Link to={bindTo(info)}>{info.level === 'workspace' ? 'Bind a catalog' : 'Open the workspaces'}</Link></p>
      ) : null}
    </div>
  )
}

export default function CatalogScopeLine({ onChange }) {
  const info = useSyncExternalStore(subscribe, getScopeInfo, () => null)
  const widened = useSyncExternalStore(subscribe, isWidened, () => false)
  // an organization view reached by widening says so; an organization that is simply the level offers no way back
  const shown = info && widened && info.level === 'org' ? info : info
  return <ScopeLineView info={shown} widened={widened} onWiden={() => { setWidened(true); if (onChange) onChange() }} onNarrow={() => { setWidened(false); if (onChange) onChange() }} />
}
