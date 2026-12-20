import { useEffect, useMemo, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useSearchParams } from 'react-router-dom'
import { apiFetch, isScopeChange, unlessScopeChanged } from '../api'
import { useStore } from '../store'
import { customRolesApi } from '../workspaceApi'
import { MANAGE_REASON, Pill } from '../components/ds/Wf'
import DisabledAction from '../components/run/DisabledAction'
import InfoTip from '../components/ds/InfoTip'
import Alert from '../components/ds/Alert'
import StatTile from '../components/ds/StatTile'
import TreeView from '../components/ds/TreeView'
import { buildIndex } from '../ds/explorer'
import { MAX_RUN_LOOKUPS, foundLine, isUuid, parseRunIds, runIdsLine } from '../ds/adminView'
import {
  HISTORY_FETCH, HISTORY_SHOWN, KIND_FILTERS, LOCAL_ROLES_NOTE, PEOPLE_LEVELS, SPEND_NOTE, accessGate, assetRows, buildTree, confirmMatches, createError, deleteBlock,
  deleteFailure, detailsFacts, filterByKind, filterPeople, filterTree, fitCounts, headerStrip, heldCounts, historyRows, manageLine, mergeRuns, myAccessLine,
  peopleCaption, peopleEmptyLine, peopleRows, pickInitialNode, renameError, runRows, runsEmptyLine, runsPath, treeCaption, treeRows,
} from '../ds/namespaceConsole'
import LevelHome from './explorer/LevelHome'
import RegisterAssetDialog from './explorer/RegisterAssetDialog'
import { GrantDialogs, usePrincipalChoices } from './explorer/common'
import { fmtWhen } from '../runsShared'
import { ExplorerAssets } from './explorer/NodePage'
import FitPanel from './NamespaceFit'
import { CATALOG_HINT, CATALOG_LABEL, CATALOG_LABEL_PLURAL, catalogWord } from '../ds/terms'

// Namespaces console (Admin > Namespaces), in the Catalog Explorer's visual language: a tree card on the left, the selected
// node on the right (header card with a summary strip, then Overview, Details, Access, Assets, Runs, Settings). The Overview, the asset table and the
// grants table are the Explorer's own components; the answers (effective, access, can_manage, summary, assets, grants)
// are the server's, this file only lays them out. The parts below take plain props so they render on their own.

const INPUT = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 placeholder:text-gray-600 focus:outline-none focus:border-cyan-500/40'
const BTN = 'px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-200 text-xs font-mono hover:bg-cyan-500/25 disabled:opacity-40'
export const TABS = [['overview', 'Overview'], ['details', 'Details'], ['access', 'Access'], ['assets', 'Assets'], ['runs', 'Runs'], ['settings', 'Settings']]
const EMPTY_ASSETS = 'No assets yet. Assets appear when a connector or run registers them.'

const ICONS = {
  org: 'M3 21V7l9-4 9 4v14M9 21v-6h6v6M8 10h1m3 0h1m3 0h1',
  catalog: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z',
  namespace: 'M12 3l9 5-9 5-9-5 9-5zM3 13l9 5 9-5M3 17.5l9 5 9-5',
}
export function NodeIcon({ kind, className = 'w-3.5 h-3.5' }) {
  return (
    <svg viewBox="0 0 24 24" className={className} fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={ICONS[kind] || ICONS.namespace} />
    </svg>
  )
}

const ROW_BADGES = new Set(['default', 'mirror', 'runs', 'assets', 'empty'])
const TONE = { info: 'info', muted: 'plain' }

function Badge({ b }) {
  return <span data-testid={`badge-${b.id}`}><Pill tone={TONE[b.tone] || 'plain'} dashed={b.id === 'empty'}>{b.text}</Pill></span>
}

function Field({ label, children, grow }) {
  return (
    <label className={`flex flex-col gap-1 text-xs text-gray-500 ${grow ? 'flex-1 min-w-[10rem]' : ''}`}>
      <span>{label}</span>{children}
    </label>
  )
}

/** Left pane: toolbar (create actions), filter and kinds select, the tree (shared TreeView). `create` = null | 'catalog' |
 * 'namespace' (which form is open). `expanded` (a Set of catalog ids) and `kind` are optional: all catalogs open, all kinds. */
export function ConsoleTree({ tree, query, onQuery, selected, onSelect, create, onCreate, catalogs, onSubmitCreate, canCreate, disabledReason, expanded, onToggle, kind = '', onKind }) {
  const shown = filterByKind(filterTree(tree, query), kind)
  const [name, setName] = useState('')
  const [parent, setParent] = useState('')
  const err = create ? createError(create, name, parent) : ''
  const open = expanded || new Set(tree.catalogs.map(c => c.id))
  const rows = treeRows(shown, { expanded: open, query }).map(r => ({
    ...r, icon: <span className={r.id === selected ? 'text-cyan-300' : 'text-gray-500'}><NodeIcon kind={r.kind} /></span>,
    trailing: r.badges.filter(b => ROW_BADGES.has(b.id)).map(b => <Badge key={b.id} b={b} />),
  }))
  return (
    <aside className="space-y-3" data-testid="ns-tree">
      <div className="flex flex-wrap gap-2" data-testid="ns-toolbar">
        {canCreate
          ? <><button type="button" className={BTN} data-testid="new-catalog" aria-pressed={create === 'catalog'} onClick={() => onCreate(create === 'catalog' ? null : 'catalog')}>+ New {catalogWord()}</button>
            <button type="button" className={BTN} data-testid="new-namespace" aria-pressed={create === 'namespace'} onClick={() => onCreate(create === 'namespace' ? null : 'namespace')}>+ New namespace</button></>
          : <><DisabledAction label={`New ${catalogWord()}`} reason={disabledReason || MANAGE_REASON} /><DisabledAction label="New namespace" reason={disabledReason || MANAGE_REASON} /></>}
      </div>
      {create && canCreate ? (
        <form className="space-y-2 rounded border border-cyan-500/20 bg-cyan-500/[0.04] p-3" data-testid="create-form"
          onSubmit={e => { e.preventDefault(); if (!err) { onSubmitCreate(create, name.trim(), parent); setName('') } }}>
          {create === 'namespace' ? (
            <Field label={`In ${catalogWord(1)}`}>
              <select aria-label={CATALOG_LABEL} className={INPUT} value={parent} onChange={e => setParent(e.target.value)}>
                <option value="">{CATALOG_LABEL}…</option>
                {catalogs.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
              </select>
            </Field>
          ) : null}
          <Field label={create === 'catalog' ? `New ${catalogWord(1)} name` : 'New namespace name'}>
            <input aria-label={create === 'catalog' ? `New ${catalogWord(1)} name` : 'New namespace name'} className={INPUT} value={name} onChange={e => setName(e.target.value)} />
          </Field>
          <div className="flex items-center gap-2">
            <button className={BTN} disabled={!!err} data-testid="create-submit">{create === 'catalog' ? `Add ${catalogWord(1)}` : 'Add namespace'}</button>
            {name && err ? <span className="cc-text-label text-gray-500">{err}</span> : null}
          </div>
        </form>
      ) : null}
      <div className="flex gap-1">
        <input aria-label={`Search ${catalogWord(2)} and namespaces`} type="search" className={`${INPUT} flex-1 min-w-0`} value={query} onChange={e => onQuery(e.target.value)} placeholder="Filter…" data-testid="tree-filter" />
        <select aria-label="Kinds" className={INPUT} value={kind} onChange={e => onKind && onKind(e.target.value)} data-testid="tree-kinds">
          {KIND_FILTERS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
        </select>
      </div>
      <div className="flex items-center gap-1.5 cc-text-label text-gray-500 font-mono" data-testid="tree-caption-row">
        <NodeIcon kind="org" className="w-3 h-3" /><span>{tree.org ? tree.org.name : 'Organization'}</span><span className="text-gray-700">·</span><span data-testid="tree-caption">{treeCaption(shown, query)}</span>
      </div>
      {rows.length
        ? <TreeView rows={rows} selectedId={selected} onToggle={query.trim() || !onToggle ? undefined : onToggle} onOpen={onSelect} label={`${CATALOG_LABEL_PLURAL} and namespaces`} testid="ns-tree-rows" guides />
        : <p className="text-gray-600 text-xs">{query.trim() || kind ? 'Nothing matches.' : `No ${catalogWord(2)} yet.`}</p>}
    </aside>
  )
}

/** The compact summary: who made it and when, where it is, how many people reach it, its size and this month's spend. */
export function DetailStrip({ chips, testid = 'detail-strip', onMore }) {
  return (
    <ul className="mt-2 flex flex-wrap items-center gap-1.5 list-none p-0" data-testid={testid} aria-label="Summary">
      {chips.map(c => (
        <li key={c.key} data-testid={`chip-${c.key}`} title={c.title || undefined}
          className="px-2 py-0.5 rounded-full bg-white/5 border border-white/10 cc-text-label text-gray-300">{c.text}</li>
      ))}
      {onMore ? <li><button type="button" className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="strip-more" onClick={onMore}>All details</button></li> : null}
    </ul>
  )
}

/** The node's header card: icon, name, kind, MANAGE / READ-ONLY, path (each level a link), id, created by / at. */
export function NodeHeader({ node, detail, onSelect, tabs, people = null, strip = true, now }) {
  const path = detail && detail.path ? detail.path : [{ id: node.id, name: node.name, kind: node.kind }]
  const mirror = detail && detail.mirror
  const manage = detail ? detail.can_manage : null
  return (
    <div className="glass-card p-4 pb-0 space-y-3" data-testid="ns-header">
      <div className="flex items-start gap-3">
        <span className="shrink-0 w-10 h-10 rounded-lg bg-cyan-500/10 border border-cyan-500/20 text-cyan-300 flex items-center justify-center"><NodeIcon kind={node.kind} className="w-5 h-5" /></span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-lg font-bold text-white truncate">{node.name}</h2>
            <Pill>{node.kind === 'catalog' ? catalogWord(1) : node.kind}</Pill>
            {manage === null ? null : manage ? <Pill tone="ok">MANAGE</Pill> : <Pill>READ-ONLY</Pill>}
            {mirror ? <Pill tone="info">Mirror</Pill> : node.id === 'cat_default' || node.id === 'ns_default' ? <Pill tone="info">Default</Pill> : null}
          </div>
          <nav aria-label="Path" className="mt-1 flex flex-wrap items-center gap-1 cc-text-label font-mono text-gray-500" data-testid="ns-path">
            {path.map((p, i) => (
              <span key={p.id} className="flex items-center gap-1">
                {i > 0 ? <span className="text-gray-700">›</span> : null}
                {p.kind === 'org' || p.id === node.id ? <span className={p.id === node.id ? 'text-gray-300' : ''}>{p.name}</span>
                  : <button type="button" className="hover:text-cyan-300 hover:underline" onClick={() => onSelect(p.id)}>{p.name}</button>}
              </span>
            ))}
          </nav>
          <div className="mt-0.5 cc-text-label font-mono text-gray-600" data-testid="ns-meta"><span>{node.id}</span></div>
          {strip ? <DetailStrip chips={headerStrip(node, detail, { people, now })} testid="header-strip" /> : null}
        </div>
      </div>
      {tabs}
    </div>
  )
}

export function OverviewTab({ node, detail, grantCount, nameOf, showStats = true, showStrip = true, people = null, onDetails, now }) {
  if (!detail) return <p className="text-xs text-gray-500">Loading…</p>
  const s = detail.summary
  const isNs = node.kind === 'namespace'
  const assets = s && s.assets ? Object.values(s.assets).reduce((a, b) => a + (Number(b) || 0), 0) : 0
  return (
    <div className="space-y-4" data-testid="tab-overview">
      {showStrip ? <DetailStrip chips={headerStrip(node, detail, { people, now })} testid="overview-strip" onMore={onDetails} /> : null}
      {showStats ? (
        <div className="grid grid-cols-2 xl:grid-cols-4 gap-3" data-testid="ns-stats">
          <StatTile testid="stat-runs" label="Runs" value={s ? (s.runs ?? 0) : '—'}
            sub={!s ? 'Not visible to you' : isNs ? (s.runs ? 'assigned to this namespace' : 'No runs yet. Runs land here when they are assigned to it.') : 'in the namespaces below'} />
          <StatTile testid="stat-assets" label={isNs ? 'Assets' : 'Namespaces'} value={s ? (isNs ? assets : (s.namespaces ?? 0)) : '—'}
            sub={!s ? 'Not visible to you' : isNs ? (assets ? 'registered here' : EMPTY_ASSETS) : (s.namespaces ? `in this ${catalogWord()}` : 'No namespaces yet. Create one from the toolbar.')} />
          <StatTile testid="stat-spend" label="Spend · this month" value={s && Number.isFinite(s.month_usd) ? `$${s.month_usd.toFixed(2)}` : '—'}
            sub={!s ? 'Not visible to you' : Number.isFinite(s.budget_usd) ? `budget $${s.budget_usd.toFixed(2)}` : 'No budget set'} />
          <StatTile testid="stat-grants" label="Grants" value={grantCount || 0}
            sub={grantCount ? 'set on this node' : 'No grants on this node. Inherited grants still apply.'} />
        </div>
      ) : null}
      <section className="space-y-1" data-testid="ns-facts">
        {detail.summary ? <p className="cc-text-label text-gray-500" data-testid="spend-note">{SPEND_NOTE}</p> : null}
        <p className="text-xs text-gray-300" data-testid="manage-line">{manageLine(detail, nameOf)}</p>
      </section>
    </div>
  )
}

const KIND_TEXT = { person: 'Person', group: 'Group', application: 'Application' }

// Everyone who can reach the node, one table: each person, group or application with the level the catalog decided for them here and
// where it comes from (organization role, a grant set here or above, a custom role). Grants set here carry a Revoke button.
// `people` = {list, truncated, error} of GET /api/catalog/nodes/{id}/people, or null; without it the table is the explicit grants.
// `onGrant` / `onRevoke` (the Explorer's grant dialogs, run by the page) are given only to someone who can change grants.
export function AccessTab({ detail, grants, grantsError, assignments, pathIds, nameOf, canManage, mode, people = null, onGrant, onRevoke, grantNote }) {
  const gate = accessGate(canManage, grantsError)
  const [query, setQuery] = useState('')
  const [level, setLevel] = useState('')
  const all = gate ? [] : peopleRows(people && !people.error ? people.list : null, grants, assignments, pathIds)
  const rows = filterPeople(all, { query, level })
  const acts = !gate && !!onGrant
  const explicit = (grants || []).length
  const empty = gate ? '' : peopleEmptyLine(explicit, all.length)
  return (
    <div className="space-y-3" data-testid="tab-access">
      <p className="text-xs text-gray-300" data-testid="my-access">You: {myAccessLine(detail, nameOf) || 'not loaded'}</p>
      {gate ? <p className="text-xs text-gray-500" data-testid="access-gate">{gate}</p>
        : (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2" data-testid="people-toolbar">
              <h4 className="text-sm font-bold text-white mr-2">People with access</h4>
              <input type="search" aria-label="Search people" className={`${INPUT} flex-1 min-w-[10rem] max-w-xs`} value={query} onChange={e => setQuery(e.target.value)} placeholder="Search name, role or source…" data-testid="people-search" />
              <select aria-label="Level" className={INPUT} value={level} onChange={e => setLevel(e.target.value)} data-testid="people-level">
                {PEOPLE_LEVELS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
              </select>
              <span className="flex-1" />
              {acts ? <button type="button" className={BTN} data-testid="grant-open" onClick={onGrant}>+ Grant</button> : null}
            </div>
            {people && people.error ? <p className="text-xs text-amber-300" data-testid="people-error" role="alert">{`People not loaded (${people.error}); showing the explicit grants only.`}</p> : null}
            {empty ? <p className="text-xs text-gray-400" data-testid="no-grants-line">{empty}</p> : null}
            {all.length === 0 ? null : rows.length === 0 ? <p className="text-xs text-gray-500" data-testid="no-people-match">Nobody matches.</p> : (
              <div className="overflow-x-auto">
                <table className="w-full text-xs" data-testid="access-table">
                  <thead><tr className="text-left text-gray-500"><th className="py-1 pr-3">Who</th><th className="pr-3">Kind</th><th className="pr-3">Level here</th><th className="pr-3">Where it comes from</th><th className="pr-3">Status</th>{acts ? <th /> : null}</tr></thead>
                  <tbody>{rows.map(r => (
                    <tr key={r.key} className={`border-t border-white/5 align-top ${r.active ? '' : 'opacity-60'}`} data-testid="people-row" data-level={r.levelKey} data-inherited={/^Inherited/.test(r.source) ? 'yes' : 'no'}>
                      <td className="py-1.5 pr-3"><span className="text-gray-100">{r.who}</span>{r.role ? <span className="ml-1.5 text-gray-600">{r.role}</span> : null}</td>
                      <td className="py-1.5 pr-3 text-gray-400">{KIND_TEXT[r.kind] || r.kind}</td>
                      <td className="py-1.5 pr-3 whitespace-nowrap"><span className={r.levelKey === 'manage' ? 'text-emerald-300' : r.levelKey === 'none' ? 'text-gray-500' : 'text-gray-100'}>{r.level}</span>{r.capped ? <span className="ml-1 text-amber-300" title="The role caps the grant below what was granted">capped</span> : null}</td>
                      <td className="py-1.5 pr-3"><span className={/^Granted here/.test(r.source) ? 'text-emerald-300' : 'text-gray-300'}>{r.source}</span>
                        {r.also.map(t => <div key={t} className="cc-text-label text-gray-500">{t}</div>)}</td>
                      <td className={`py-1.5 pr-3 ${r.active ? 'text-gray-300' : 'text-gray-500'}`}>{r.status}</td>
                      {acts ? <td className="py-1.5 text-right whitespace-nowrap">{onRevoke
                        ? r.revocable.map(g => <button key={g.key} type="button" className="cc-text-label font-mono text-red-300 hover:text-red-200" data-testid="revoke-open" onClick={() => onRevoke(g)}>Revoke</button>)
                        : null}</td> : null}
                    </tr>))}</tbody>
                </table>
              </div>
            )}
            {all.length ? <p className="cc-text-label text-gray-500" data-testid="people-caption">{peopleCaption(rows.length, all.length, !!(people && people.truncated))}</p> : null}
          </div>
        )}
      {!gate ? <p className="cc-text-label text-gray-500" data-testid="cap-note">A person&apos;s role can cap what a grant allows; the level shown is what the catalog decides for them on this node.</p> : null}
      {grantNote ? <p className="cc-text-label text-gray-500" data-testid="grant-note">{grantNote}</p> : null}
      {mode !== 'shared' ? <p className="cc-text-label text-gray-500" data-testid="roles-note">{LOCAL_ROLES_NOTE}</p>
        : assignments === null ? <p className="cc-text-label text-gray-500" data-testid="roles-note">Custom-role assignments could not be loaded.</p> : null}
    </div>
  )
}

function CopyButton({ text }) {
  const [done, setDone] = useState(false)
  const copy = () => {
    try { navigator.clipboard.writeText(text).then(() => { setDone(true); setTimeout(() => setDone(false), 1500) }).catch(() => {}) } catch { /* clipboard unavailable */ }
  }
  return <button type="button" className="ml-2 px-1.5 py-0.5 rounded border border-white/10 cc-text-label font-mono text-gray-400 hover:text-cyan-300 hover:border-cyan-500/30" data-testid="copy-id" onClick={copy} aria-label={`Copy ${text}`}>{done ? 'Copied' : 'Copy'}</button>
}

// The node's metadata in one card: who made it and when, where it sits, its id, size and spend.
export function DetailsTab({ node, detail, grantCount, childCount, people = null, history = null, nameOf, onSelect, now }) {
  const [shown, setShown] = useState(HISTORY_SHOWN)
  if (!detail) return <p className="text-xs text-gray-500">Loading…</p>
  const facts = detailsFacts(node, detail, { grants: grantCount, people: people && !people.error ? people.list.length : null, children: childCount, now })
  return (
    <div className="space-y-2" data-testid="tab-details">
      <dl className="grid grid-cols-[10rem_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-xs" data-testid="details-list">
        {facts.flatMap(f => [
          <dt key={`k${f.key}`} className="text-gray-500">{f.label}</dt>,
          <dd key={`v${f.key}`} className="text-gray-100 break-words" data-testid={`fact-${f.key}`}>
            {f.link && onSelect ? <button type="button" className="text-cyan-300 hover:underline" onClick={() => onSelect(f.link.id)}>{f.value}</button> : <span className={f.key === 'id' ? 'font-mono' : ''}>{f.value}</span>}
            {f.copy ? <CopyButton text={f.copy} /> : null}
          </dd>,
        ])}
      </dl>
      {detail.summary ? <p className="cc-text-label text-gray-500" data-testid="spend-note">{SPEND_NOTE}</p> : null}
      <p className="text-xs text-gray-300" data-testid="manage-line">{manageLine(detail, nameOf)}</p>
      {history ? <RecentChanges history={history} shown={shown} onMore={() => setShown(n => n + 10)} now={now} /> : null}
    </div>
  )
}

// The audit log's record of changes to this node: who did what and when, newest first.
function RecentChanges({ history, shown, onMore, now }) {
  const v = historyRows(history.list, { now, shown })
  return (
    <section className="pt-2 border-t border-white/5" data-testid="recent-changes">
      <h4 className="text-xs font-semibold text-gray-300 mb-1.5">Recent changes</h4>
      {history.error ? <p className="text-xs text-red-300" role="alert" data-testid="history-error">{`Changes not loaded: ${history.error}`}</p>
        : history.loading && !v.rows.length ? <p className="text-xs text-gray-500">Loading changes…</p>
        : v.empty ? <p className="text-xs text-gray-500" data-testid="history-empty">{v.empty}</p> : (
          <ul className="space-y-1.5 text-xs" data-testid="history-list">
            {v.rows.map(r => (
              <li key={r.key} className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4" data-testid="history-row">
                <span className="text-gray-100 break-words"><span className="text-gray-400">{r.who}</span> {'·'} {r.what}</span>
                <span className="text-gray-500 whitespace-nowrap text-right" title={r.abs}>{r.abs}{r.rel ? ` (${r.rel})` : ''}</span>
              </li>))}
          </ul>)}
      {v.hidden > 0 ? <button type="button" className={`${BTN} mt-2`} data-testid="history-more" onClick={onMore}>{`Show more (${v.hidden})`}</button> : null}
    </section>
  )
}

export function AssetsTab({ node, detail }) {
  if (node.kind !== 'namespace') return <p className="text-xs text-gray-500" data-testid="tab-assets">Assets live in namespaces. Select one below this catalog.</p>
  if (!detail) return <p className="text-xs text-gray-500">Loading…</p>
  if (detail.assets === null || detail.assets === undefined) return <p className="text-xs text-gray-500" data-testid="tab-assets">The contents of this namespace are not visible to you.</p>
  const rows = assetRows(detail.assets)
  return (
    <div data-testid="tab-assets">
      {rows.length === 0 ? <p className="text-xs text-gray-500" data-testid="no-assets">No assets in this namespace.</p> : (
        <table className="w-full text-xs">
          <thead><tr className="text-left text-gray-500"><th className="py-1 pr-2">Type</th><th className="pr-2">Name</th><th className="pr-2">Owner</th><th>Description</th></tr></thead>
          <tbody>{rows.map(a => <tr key={a.id} className="border-t border-white/5"><td className="py-1 pr-2">{a.type}</td><td className="pr-2">{a.name}</td><td className="pr-2">{a.owner}</td><td className="text-gray-500">{a.description}</td></tr>)}</tbody>
        </table>
      )}
    </div>
  )
}

function RunsTable({ name, count, runs, onMore }) {
  if (!runs) return null
  const rows = runRows(runs.list)
  if (runs.error) return <p className="text-xs text-red-300" data-testid="runs-error" role="alert">{`Runs not loaded: ${runs.error}`}</p>
  if (!rows.length) return <p className="text-xs text-gray-500" data-testid="runs-empty">{runs.loading ? 'Loading runs…' : runsEmptyLine(count || 0, name)}</p>
  return (
    <div className="space-y-2" data-testid="runs-table-wrap">
      <div className="overflow-x-auto">
        <table className="w-full text-xs" data-testid="runs-table">
          <thead><tr className="text-left text-gray-500"><th className="py-1 pr-2">Started</th><th className="pr-2">Run</th><th className="pr-2">Status</th><th className="pr-2">Agent · model</th><th className="pr-2 text-right">Cost</th><th className="text-right">Tokens</th></tr></thead>
          <tbody>{rows.map(r => (
            <tr key={r.id} className="border-t border-white/5" data-testid="run-row">
              <td className="py-1 pr-2 text-gray-400 whitespace-nowrap">{fmtWhen(r.started)}</td>
              <td className="pr-2"><Link to={`/runs/${r.id}`} className="font-mono text-cyan-300 hover:underline" title={r.title ? `${r.title} · ${r.id}` : r.id}>{r.short}</Link></td>
              <td className={`pr-2 ${r.status === 'Active' ? 'text-emerald-300' : 'text-gray-300'}`}>{r.status}</td>
              <td className="pr-2 text-gray-300">{r.who || <span className="text-gray-600">—</span>}</td>
              <td className="pr-2 text-right font-mono text-gray-200">{r.cost}</td>
              <td className="text-right font-mono text-gray-300" title={r.tokenTitle}>{r.tokens}</td>
            </tr>))}</tbody>
        </table>
      </div>
      <div className="flex items-center gap-3">
        <span className="cc-text-label text-gray-500" data-testid="runs-shown">{runs.hasMore ? (count > rows.length ? `Showing the latest ${rows.length} of ${count}` : `Showing the latest ${rows.length}`) : `${rows.length} ${rows.length === 1 ? 'run' : 'runs'} listed`}</span>
        {runs.hasMore ? <button type="button" className={BTN} data-testid="runs-more" disabled={runs.loading} onClick={onMore}>{runs.loading ? 'Loading…' : 'Load more'}</button> : null}
      </div>
    </div>
  )
}

export function RunsTab({ node, detail, canManage, onAssign, onLookup, known, runs, onMore }) {
  const [text, setText] = useState('')
  const [done, setDone] = useState('')
  const ids = parseRunIds(text).ids
  const idKey = ids.join(',')
  useEffect(() => {
    if (!onLookup || !ids.length) return undefined
    const t = setTimeout(() => onLookup(ids), 400)
    return () => clearTimeout(t)
  }, [idKey]) // eslint-disable-line react-hooks/exhaustive-deps -- `known` only caches answers
  if (node.kind !== 'namespace') return <p className="text-xs text-gray-500" data-testid="tab-runs">Runs belong to namespaces. Select one below this catalog.</p>
  const count = detail && detail.summary ? detail.summary.runs : null
  return (
    <div className="space-y-3" data-testid="tab-runs">
      <p className="text-xs text-gray-300" data-testid="runs-count">{count === null ? 'Run count not visible to you.' : `${count} ${count === 1 ? 'run' : 'runs'} in this namespace.`}</p>
      <RunsTable name={node.name} count={count} runs={runs} onMore={onMore} />
      <form className="space-y-2 border-t border-white/5 pt-3" data-testid="assign-runs" onSubmit={e => { e.preventDefault(); onAssign(ids).then(n => { setDone(`Moved ${n} run(s) into ${node.name}`); setText('') }).catch(() => {}) }}>
        <Field label={`Move runs into ${node.name}`}>
          <textarea aria-label="Run ids" className="bg-white/5 px-2 py-1 rounded w-full box-border resize-y font-mono text-xs" rows={3} value={text}
            onChange={e => setText(e.target.value)} placeholder="Run ids, one per line or comma-separated" disabled={!canManage} />
        </Field>
        <p className="cc-text-label text-gray-500" data-testid="run-ids-line" aria-live="polite">{runIdsLine(text)}{foundLine(ids, known) ? ` · ${foundLine(ids, known)}` : ''}</p>
        {canManage ? <button className={BTN} disabled={ids.length === 0}>Move runs here</button> : <DisabledAction label="Move runs here" reason={MANAGE_REASON} />}
        {done ? <span className="ml-2 text-xs text-emerald-300" role="status">{done}</span> : null}
      </form>
      <p className="cc-text-label text-gray-500">A run that was in another namespace is moved; its sub-agent runs move with it.</p>
    </div>
  )
}

export function SettingsTab({ node, detail, grantCount, childCount, onRename, onDelete }) {
  const canManage = !!(detail && detail.can_manage)
  const [name, setName] = useState(node.name)
  const [typed, setTyped] = useState('')
  const rErr = renameError(node, name)
  const block = deleteBlock(node, { canManage, held: heldCounts(node, detail, grantCount, childCount), mirror: detail && detail.mirror })
  const ready = confirmMatches(node, typed)
  return (
    <div className="space-y-4" data-testid="tab-settings">
      <form className="flex flex-wrap items-end gap-2" data-testid="rename-node" onSubmit={e => { e.preventDefault(); if (!rErr) onRename(name.trim()) }}>
        <Field label="Name" grow><input aria-label="New name" className={INPUT} value={name} onChange={e => setName(e.target.value)} disabled={!canManage} /></Field>
        {canManage ? <button className={BTN} disabled={!!rErr}>Rename</button> : <DisabledAction label="Rename" reason={MANAGE_REASON} />}
        <p className="w-full cc-text-label text-gray-500">Renaming changes the display name only. IDs never change.</p>
      </form>
      <div className="border-t border-white/5 pt-3 space-y-2" data-testid="delete-section">
        <h2 className="text-sm font-bold text-white">Delete {node.kind}</h2>
        {block ? <DisabledAction label={`Delete ${node.kind}`} reason={block} tone="danger" testid="delete-blocked" />
          : (
            <div className="space-y-2">
              <p className="text-xs text-gray-400">It is empty. Type its name, <b>{node.name}</b>, to delete it. This cannot be undone.</p>
              <div className="flex flex-wrap items-center gap-2">
                <input aria-label="Type the name to confirm" className={INPUT} value={typed} onChange={e => setTyped(e.target.value)} />
                {ready ? <DisabledAction label={`Delete ${node.kind}`} tone="danger" testid="delete-go" onClick={() => onDelete(typed)} />
                  : <DisabledAction label={`Delete ${node.kind}`} tone="danger" testid="delete-wait" reason="Type the exact name first" />}
              </div>
            </div>
          )}
      </div>
    </div>
  )
}

// ---- data ------------------------------------------------------------------------------------------------------

async function getJson(path) {
  const r = await apiFetch(path)
  const d = await r.json().catch(e => { if (isScopeChange(e)) throw e; return {} })
  return { ok: r.ok, status: r.status, data: d }
}

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined })
  const d = await r.json().catch(e => { if (isScopeChange(e)) throw e; return {} })
  if (!r.ok) throw Object.assign(new Error(method === 'DELETE' ? deleteFailure(r.status, d) : (d.error || `HTTP ${r.status}`)), { status: r.status, body: d })
  return d
}

const FIT_KEY = 'cc.namespaces.fit'
function readFit() { try { return window.localStorage.getItem(FIT_KEY) === 'open' } catch { return false } }
function saveFit(open) { try { window.localStorage.setItem(FIT_KEY, open ? 'open' : 'closed') } catch { /* storage unavailable */ } }

function Tabs({ tab, onTab }) {
  return (
    <div role="tablist" aria-label="Node sections" className="flex gap-1 overflow-x-auto">
      {TABS.map(([id, label]) => (
        <button key={id} role="tab" type="button" aria-selected={tab === id} data-testid={`tab-${id}`} onClick={() => onTab(id)}
          className={`px-3 py-2 text-xs font-mono -mb-px whitespace-nowrap ${tab === id ? 'text-cyan-400 border-b-2 border-cyan-400' : 'text-gray-500 hover:text-gray-300'}`}>{label}</button>
      ))}
    </div>
  )
}

function Section({ title, hint, children, right }) {
  return (
    <section className="glass-card p-4 space-y-3">
      <div className="flex items-start justify-between gap-2 flex-wrap">
        <div>
          <h3 className="text-sm font-bold text-white">{title}</h3>
          {hint ? <div className="cc-text-label text-gray-500 font-mono">{hint}</div> : null}
        </div>
        {right || null}
      </div>
      {children}
    </section>
  )
}

export function NamespaceConsole() {
  const ctx = useStore(s => s.catalogContext)
  const mode = ctx && ctx.mode ? ctx.mode : 'local'
  const isAdmin = !!ctx && ctx.role === 'admin'
  const [params, setParams] = useSearchParams()
  const [version, setVersion] = useState(0)
  const [tree, setTree] = useState({ nodes: [], error: '', loaded: false })
  const [details, setDetails] = useState({})
  const [detailsLoaded, setDetailsLoaded] = useState(false)
  const [grantCounts, setGrantCounts] = useState({})
  const [query, setQuery] = useState('')
  const [kindFilter, setKindFilter] = useState('')
  const [expanded, setExpanded] = useState(null)
  const [create, setCreate] = useState(null)
  const [msg, setMsg] = useState('')
  const [grants, setGrants] = useState({ list: [], error: '' })
  const [people, setPeople] = useState(null)
  const [history, setHistory] = useState(null)
  const [assignments, setAssignments] = useState(undefined)
  const [known, setKnown] = useState({})
  const [fitOpen, setFitOpen] = useState(readFit)
  const [registering, setRegistering] = useState(false)
  const [runs, setRuns] = useState(null)
  const [granting, setGranting] = useState(false)
  const [revoking, setRevoking] = useState(null)

  const selected = params.get('node') || ''
  const tabParam = params.get('tab')
  const tab = TABS.some(([id]) => id === tabParam) ? tabParam : 'overview'
  const go = (nodeId, nextTab, replace = false) => setParams(p => {
    const q = new URLSearchParams(p)
    if (nodeId) q.set('node', nodeId); else q.delete('node')
    if (nextTab && nextTab !== 'overview') q.set('tab', nextTab); else q.delete('tab')
    return q
  }, { replace })
  const setSelected = id => go(id, 'overview')
  const setTab = t => go(selected, t)

  useEffect(() => {
    let live = true
    getJson('/api/catalog/tree').then(r => { if (live) setTree({ nodes: r.ok ? r.data.nodes || [] : [], error: r.ok ? '' : r.data.error || `HTTP ${r.status}`, loaded: true }) })
      .catch(unlessScopeChanged(e => { if (live) setTree({ nodes: [], error: e.message || 'unavailable', loaded: true }) }))
    getJson('/api/admin/catalog/grants').then(r => {
      if (!live || !r.ok) return
      const c = {}
      for (const g of r.data.grants || []) c[g.scope] = (c[g.scope] || 0) + 1
      setGrantCounts(c)
    }).catch(unlessScopeChanged(() => {}))
    return () => { live = false }
  }, [version])

  const fetchable = tree.nodes.filter(n => ['org', 'catalog', 'namespace'].includes(n.kind))
  const listed = fetchable.filter(n => n.kind !== 'org')
  const key = fetchable.map(n => n.id).join(',')
  useEffect(() => {
    if (!tree.loaded) return undefined
    let live = true
    Promise.all(fetchable.map(n => getJson(`/api/catalog/nodes/${encodeURIComponent(n.id)}`).then(r => [n.id, r.ok ? r.data : null]).catch(() => [n.id, null])))
      .then(rows => { if (live) { setDetails(Object.fromEntries(rows.filter(([, v]) => v))); setDetailsLoaded(true) } })
    return () => { live = false }
  }, [key, version, tree.loaded]) // eslint-disable-line react-hooks/exhaustive-deps -- `fetchable` is derived from `key`

  useEffect(() => {
    if (mode !== 'shared') { setAssignments(null); return undefined }
    let live = true
    customRolesApi.assignments().then(l => { if (live) setAssignments(l) }).catch(unlessScopeChanged(() => { if (live) setAssignments(null) }))
    return () => { live = false }
  }, [mode, version])

  const info = details
  const built = useMemo(() => buildTree(tree.nodes, info, grantCounts), [tree.nodes, info, grantCounts])
  const index = useMemo(() => buildIndex(tree.nodes), [tree.nodes])
  const node = listed.find(n => n.id === selected) || null
  const detail = node ? details[node.id] || null : null
  const canManage = !!(detail && detail.can_manage)
  const nameOf = id => tree.nodes.find(n => n.id === id)?.name || id

  // Open the namespace with the most runs (else the first catalog) once the answers are in; the URL then keeps the choice.
  useEffect(() => {
    if (selected || !detailsLoaded || !listed.length) return
    const pick = pickInitialNode(tree.nodes, details)
    if (pick) go(pick, null, true)
  }, [selected, detailsLoaded, tree.nodes, details]) // eslint-disable-line react-hooks/exhaustive-deps

  // The catalog holding the selection is open in the tree, and stays open.
  useEffect(() => {
    if (!node) return
    const cat = node.kind === 'namespace' ? node.parent : node.id
    setExpanded(prev => { const s = new Set(prev || built.catalogs.map(c => c.id)); if (s.has(cat) && prev) return prev; s.add(cat); return s })
  }, [node && node.id]) // eslint-disable-line react-hooks/exhaustive-deps
  const openSet = expanded || new Set(built.catalogs.map(c => c.id))
  const toggle = id => setExpanded(prev => { const s = new Set(prev || built.catalogs.map(c => c.id)); if (s.has(id)) s.delete(id); else s.add(id); return s })

  // Who reaches the node (the strip, Details and Access all use it): only someone who can manage it may ask.
  useEffect(() => {
    if (!node || !canManage) { setPeople(null); return undefined }
    let live = true
    getJson(`/api/catalog/nodes/${encodeURIComponent(node.id)}/people`).then(r => {
      if (live) setPeople(r.ok ? { list: r.data.people || [], truncated: !!r.data.truncated, error: '' } : { list: [], truncated: false, error: r.data.error || `HTTP ${r.status}` })
    }).catch(unlessScopeChanged(e => { if (live) setPeople({ list: [], truncated: false, error: e.message || 'unavailable' }) }))
    return () => { live = false }
  }, [node && node.id, canManage, version]) // eslint-disable-line react-hooks/exhaustive-deps

  // The audit log's changes to the node (Details tab): the same manage gate as the people list.
  useEffect(() => {
    if (!node || !canManage) { setHistory(null); return undefined }
    let live = true
    setHistory({ list: [], error: '', loading: true })
    getJson(`/api/catalog/nodes/${encodeURIComponent(node.id)}/history?limit=${HISTORY_FETCH}`).then(r => {
      if (live) setHistory({ list: r.ok ? r.data.history || [] : [], error: r.ok ? '' : r.data.error || `HTTP ${r.status}`, loading: false })
    }).catch(unlessScopeChanged(e => { if (live) setHistory({ list: [], error: e.message || 'unavailable', loading: false }) }))
    return () => { live = false }
  }, [node && node.id, canManage, version]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!node || tab !== 'access' || !canManage) { setGrants({ list: [], error: '' }); return undefined }
    let live = true
    getJson(`/api/catalog/nodes/${encodeURIComponent(node.id)}/grants`).then(r => { if (live) setGrants({ list: r.ok ? r.data.grants || [] : [], error: r.ok ? '' : r.data.error || `HTTP ${r.status}` }) })
      .catch(unlessScopeChanged(e => { if (live) setGrants({ list: [], error: e.message || 'unavailable' }) }))
    return () => { live = false }
  }, [node && node.id, tab, canManage, version]) // eslint-disable-line react-hooks/exhaustive-deps

  const nsId = node && node.kind === 'namespace' ? node.id : ''
  useEffect(() => {
    if (tab !== 'runs' || !nsId) { setRuns(null); return undefined }
    let live = true
    setRuns({ list: [], hasMore: false, next: null, loading: true, error: '' })
    getJson(runsPath(nsId, 0)).then(r => {
      if (!live) return
      if (!r.ok) throw new Error(r.data.error || `HTTP ${r.status}`)
      const m = mergeRuns([], r.data)
      setRuns({ list: m.runs, hasMore: m.hasMore, next: m.next, loading: false, error: '' })
    }).catch(unlessScopeChanged(e => { if (live) setRuns({ list: [], hasMore: false, next: null, loading: false, error: e.message || 'unavailable' }) }))
    return () => { live = false }
  }, [nsId, tab, version]) // eslint-disable-line react-hooks/exhaustive-deps
  const moreRuns = () => {
    if (!runs || runs.next === null || runs.loading) return
    const at = nsId
    setRuns(r => ({ ...r, loading: true }))
    getJson(runsPath(at, runs.next)).then(r => {
      if (!r.ok) throw new Error(r.data.error || `HTTP ${r.status}`)
      const m = mergeRuns(runs.list, r.data)
      setRuns(cur => (cur && at === nsId ? { list: m.runs, hasMore: m.hasMore, next: m.next, loading: false, error: '' } : cur))
    }).catch(unlessScopeChanged(e => setRuns(r => ({ ...r, loading: false, error: e.message || 'unavailable' }))))
  }
  const principals = usePrincipalChoices(null, isAdmin && canManage && tab === 'access')
  const act = fn => fn().then(r => { setMsg(''); setVersion(v => v + 1); return r }).catch(e => { if (!isScopeChange(e)) setMsg(e.message); throw e })
  const looked = ids => {
    const todo = ids.filter(i => isUuid(i) && known[i] === undefined).slice(0, MAX_RUN_LOOKUPS)
    if (!todo.length) return
    Promise.all(todo.map(i => apiFetch(`/api/runs/${encodeURIComponent(i)}`).then(r => [i, r.ok]).catch(() => [i, undefined])))
      .then(rows => setKnown(k => ({ ...k, ...Object.fromEntries(rows.filter(([, v]) => v !== undefined)) })))
  }
  const path = detail && detail.path ? detail.path.map(p => p.id) : []
  const childCount = node ? tree.nodes.filter(n => n.parent === node.id).length : 0
  const orgId = (tree.nodes.find(n => n.kind === 'org') || {}).id
  const canCreate = !!(orgId && details[orgId] && details[orgId].can_manage)
  const catalogs = listed.filter(n => n.kind === 'catalog')
  const submitCreate = (kind, name, parent) => act(() => (kind === 'catalog'
    ? send('POST', '/api/admin/catalog/catalogs', { name })
    : send('POST', '/api/admin/catalog/namespaces', { catalog_id: parent, name }))).then(r => { setCreate(null); setSelected(r.id) }).catch(() => {})
  const toggleFit = () => setFitOpen(o => { saveFit(!o); return !o })
  const readable = !!(detail && detail.readable === true)
  const peopleCount = people && !people.error ? people.list.length : null

  return (
    <div className="space-y-4" data-testid="admin-namespaces">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Namespaces</h1>} actions={
        <button type="button" onClick={toggleFit} aria-expanded={fitOpen} aria-controls="fit-panel" data-testid="fit-toggle"
          className={`px-3 py-1.5 rounded border text-xs font-mono ${fitOpen ? 'bg-cyan-500/15 border-cyan-500/30 text-cyan-200' : 'bg-white/5 border-white/10 text-gray-300 hover:border-white/20'}`}>
          <span aria-hidden="true">ⓘ </span>How this fits
        </button>
      }>
          <p className="text-xs text-gray-500" data-testid="ns-subtitle">
            {`${CATALOG_LABEL_PLURAL} hold namespaces, and every run belongs to one namespace. A ${catalogWord()} is ${CATALOG_HINT}.`}{' '}
            <InfoTip label="How access works here">{`A grant on a ${catalogWord()} reaches every namespace in it. Select a node to see who can reach it and why.`}</InfoTip>
          </p>
      </PageFrame>
      {tree.error || msg ? <Alert>{tree.error || msg}</Alert> : null}
      {fitOpen ? <FitPanel counts={fitCounts(tree.nodes, details)} selected={node ? { kind: node.kind, name: node.name } : null} mode={mode} onClose={toggleFit} /> : null}
      <div className="grid gap-4 lg:grid-cols-[22rem_minmax(0,1fr)] items-start">
        <section className="rounded-lg border border-white/5 p-3" aria-label="Namespaces tree">
          <ConsoleTree tree={built} query={query} onQuery={setQuery} selected={selected} onSelect={setSelected} kind={kindFilter} onKind={setKindFilter}
            expanded={openSet} onToggle={toggle} create={create} onCreate={setCreate} catalogs={catalogs} onSubmitCreate={submitCreate} canCreate={canCreate} />
        </section>
        <div className="min-w-0 space-y-4" data-testid="ns-detail">
          {!node ? (
            <div className="glass-card p-6 text-xs text-gray-500" data-testid="nothing-selected">
              {!tree.loaded || !detailsLoaded ? <span className="text-cyan-400 font-mono animate-pulse">Loading…</span>
                : listed.length ? 'Select a catalog or namespace to see what it holds, who can reach it, and to change it.' : 'Nothing to show yet. Create a catalog from the toolbar.'}
            </div>
          ) : (
            <>
              <NodeHeader node={node} detail={detail} onSelect={setSelected} people={peopleCount} strip={tab !== 'overview'} tabs={<Tabs tab={tab} onTab={setTab} />} />
              <div className="space-y-4" data-testid="ns-body">
                {tab === 'overview' ? (
                  <>
                    {readable && detail ? <DetailStrip chips={headerStrip(node, detail, { people: peopleCount })} testid="overview-strip" onMore={() => setTab('details')} /> : null}
                    {readable ? <LevelHome key={node.id} detail={detail} index={index} base="/context-catalog" isAdmin={isAdmin} /> : null}
                    <OverviewTab node={node} detail={detail} grantCount={grantCounts[node.id] || 0} nameOf={nameOf} showStats={!readable} showStrip={!readable} people={peopleCount} onDetails={() => setTab('details')} />
                  </>
                ) : null}
                {tab === 'details' ? (
                  <Section title="Details" hint="Who made it, where it sits and how big it is">
                    <DetailsTab node={node} detail={detail} grantCount={grantCounts[node.id] || 0} childCount={childCount} people={people} history={history} nameOf={nameOf} onSelect={setSelected} />
                  </Section>
                ) : null}
                {tab === 'access' ? (
                  <>
                    <Section title="Who can reach it" hint="Everyone who reaches this node: their organization role, grants here or above, and custom roles">
                      <AccessTab detail={detail} grants={grants.list} grantsError={grants.error} assignments={assignments === undefined ? null : assignments}
                        pathIds={path} nameOf={nameOf} canManage={canManage} mode={mode} people={people}
                        onGrant={canManage && isAdmin ? () => setGranting(true) : undefined} onRevoke={canManage && isAdmin ? setRevoking : undefined}
                        grantNote={canManage && !isAdmin ? 'Granting and revoking is for organization admins.' : ''} />
                    </Section>
                    <GrantDialogs nodeId={node.id} choices={principals} granting={granting} revoking={revoking}
                      onGranted={out => { setGranting(false); if (out) { setMsg(''); setVersion(v => v + 1) } }}
                      onRevoked={out => { setRevoking(null); if (out) { setMsg(''); setVersion(v => v + 1) } }} />
                  </>
                ) : null}
                {tab === 'assets' ? (
                  <Section title="Assets" hint={node.kind === 'namespace' ? 'Agents, tools, prompts and more registered in this namespace' : undefined}
                    right={node.kind === 'namespace' && isAdmin && canManage ? <button type="button" className={BTN} data-testid="register-asset" onClick={() => setRegistering(true)}>+ Register asset</button> : null}>
                    {node.kind === 'namespace' && detail && Array.isArray(detail.assets) ? <ExplorerAssets base="/context-catalog" ws={null} assets={detail.assets} mirrors={detail.asset_mirrors} empty={EMPTY_ASSETS} />
                      : <AssetsTab node={node} detail={detail} />}
                  </Section>
                ) : null}
                {tab === 'runs' ? (
                  <Section title="Runs" hint="Which namespace each run belongs to">
                    <RunsTab key={node.id} node={node} detail={detail} canManage={canManage} known={known} runs={runs} onMore={moreRuns}
                      onLookup={looked} onAssign={ids => act(() => send('POST', `/api/admin/catalog/namespaces/${node.id}/runs`, { run_ids: ids })).then(d => d.assigned ?? ids.length)} />
                  </Section>
                ) : null}
                {tab === 'settings' ? (
                  <Section title="Settings" hint="Rename, or delete when it is empty">
                    <SettingsTab key={node.id} node={node} detail={detail} grantCount={grantCounts[node.id] || 0} childCount={childCount}
                      onRename={name => act(() => send('PUT', `/api/admin/catalog/nodes/${node.id}/name`, { name })).catch(() => {})}
                      onDelete={typed => act(() => send('DELETE', `/api/admin/catalog/nodes/${node.id}`, { confirm: typed })).then(() => { go('', 'overview'); setDetailsLoaded(false) }).catch(() => {})} />
                  </Section>
                ) : null}
              </div>
            </>
          )}
        </div>
      </div>
      {registering && node ? (
        <RegisterAssetDialog schemaId={node.id} schemaLabel={`${nameOf(node.parent)} › ${node.name}`} shared={false}
          onClose={out => { setRegistering(false); if (out) setVersion(v => v + 1) }} />
      ) : null}
    </div>
  )
}
