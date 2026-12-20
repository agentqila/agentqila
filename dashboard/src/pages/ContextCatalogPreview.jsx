import { Fragment, useMemo, useState } from 'react'
import Collapsible from '../components/ds/Collapsible'
import {
  ORG, KINDS, KIND_LABEL, KIND_ICON, CLASSES, DATA_TAGS, LEVELS, VIEWER, DEPARTMENTS, NAMESPACES, ASSETS, AUDIT, FRAMEWORKS,
  assetById, nsById, departmentOf, effectiveClass, usedBy, runsOf, grantsOf, visibleAt, filterByLevel, searchAssets, buildTree,
  classificationStats,
} from './contextCatalogPreviewData'
import PageFrame from '../components/ds/PageFrame'

// MOCK-UP: every figure on these screens is sample data from contextCatalogPreviewData.js. Nothing is connected.

const CLASS_TONE = {
  public: 'border-emerald-400/40 text-emerald-300', internal: 'border-sky-400/40 text-sky-300',
  confidential: 'border-amber-400/40 text-amber-300', restricted: 'border-red-400/50 text-red-300',
  none: 'border-white/20 text-gray-400',
}
const APPROVAL_TONE = { approved: 'text-emerald-300', draft: 'text-gray-400', deprecated: 'text-amber-300' }
const BTN = 'px-2.5 py-1 rounded border border-white/20 text-xs text-gray-300 hover:bg-white/10'
const BTN_ON = 'px-2.5 py-1 rounded border border-cyan-400/50 bg-cyan-400/10 text-xs text-cyan-300'
const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'

function Chip({ children, tone = 'border-white/20 text-gray-300', title }) {
  return <span title={title} className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border cc-text-meta ${tone}`}>{children}</span>
}
export const ClassChip = ({ cls, derived }) => (
  <Chip tone={CLASS_TONE[cls || 'none']} title={derived ? 'Derived from a dependency' : undefined}>{cls || 'unclassified'}{derived ? ' (derived)' : ''}</Chip>
)
const KindChip = ({ kind }) => <Chip><span aria-hidden="true">{KIND_ICON[kind]}</span>{KIND_LABEL[kind]}</Chip>
const Approval = ({ state }) => <span className={`cc-text-meta ${APPROVAL_TONE[state]}`}>{state}</span>

function Banner() {
  return (
    <div role="note" data-testid="mockup-banner" className="rounded border border-amber-400/40 bg-amber-400/10 px-3 py-2 text-xs text-amber-200">
      <strong>Mock-up: sample data, not connected.</strong> This shows the planned Context catalog for a made-up organization ({ORG.name}). Nothing here reads or changes real data.
    </div>
  )
}

function AssetLink({ id, onOpen }) {
  const x = assetById(id)
  if (!x) return <span className="text-gray-500">{id}</span>
  return <button type="button" className="text-cyan-300 hover:underline text-left" onClick={() => onOpen(id)}>{x.name}</button>
}

// ── 1. Browse ──
function Browse({ level, query, onOpen }) {
  const [node, setNode] = useState('all')
  const assets = useMemo(() => searchAssets(filterByLevel(ASSETS, level), query), [level, query])
  const tree = useMemo(() => buildTree(assets), [assets])
  const shown = assets.filter(x => node === 'all' || x.ns === node || departmentOf(x) === node)
  const sel = (id) => (node === id ? BTN_ON : BTN)
  return (
    <div className="grid gap-4 md:grid-cols-[16rem_1fr]" data-testid="browse">
      <nav aria-label="Catalog tree" className="space-y-1 text-xs">
        <button type="button" className={`w-full text-left ${sel('all')}`} aria-pressed={node === 'all'} onClick={() => setNode('all')}>
          {ORG.name} <span className="text-gray-500">({assets.length})</span>
        </button>
        {tree.map(d => (
          <div key={d.id} className="ml-2 space-y-1">
            <button type="button" className={`w-full text-left ${sel(d.id)}`} aria-pressed={node === d.id} onClick={() => setNode(d.id)}>
              {d.name} <span className="text-gray-500">({d.count})</span>
            </button>
            {d.namespaces.map(n => (
              <div key={n.id} className="ml-3">
                <button type="button" className={`w-full text-left ${sel(n.id)}`} aria-pressed={node === n.id} onClick={() => setNode(n.id)}>
                  {n.name} <span className="text-gray-500">({n.count})</span>
                </button>
              </div>
            ))}
          </div>
        ))}
        {!tree.length && <p className="text-gray-500">Nothing at this level matches.</p>}
      </nav>
      <div>
        <p className="text-xs text-gray-500 mb-2" data-testid="browse-count">{shown.length} asset{shown.length === 1 ? '' : 's'} in view</p>
        <div className="overflow-x-auto">
          <table className="w-full text-xs" data-testid="browse-table">
            <thead><tr><th className={TH}>Asset</th><th className={TH}>Kind</th><th className={TH}>Namespace</th><th className={TH}>Owner</th><th className={TH}>Class</th><th className={TH}>State</th></tr></thead>
            <tbody>
              {shown.map(x => (
                <tr key={x.id} className="border-t border-white/5">
                  <td className={TD}><AssetLink id={x.id} onOpen={onOpen} /></td>
                  <td className={TD}><KindChip kind={x.kind} /></td>
                  <td className={`${TD} text-gray-400`}>{departmentOf(x)}/{nsById(x.ns).name}</td>
                  <td className={`${TD} ${x.owner ? 'text-gray-300' : 'text-amber-300'}`}>{x.owner || 'unowned'}</td>
                  <td className={TD}><ClassChip cls={x.class} /></td>
                  <td className={TD}><Approval state={x.approval} /></td>
                </tr>
              ))}
            </tbody>
          </table>
          {!shown.length && <p className="text-xs text-gray-500 py-4">No assets match.</p>}
        </div>
      </div>
    </div>
  )
}

// ── 2. Asset detail ──
function Facts({ rows }) {
  return <dl className="grid grid-cols-[9rem_1fr] gap-y-1.5 text-xs">{rows.map(([k, v]) => (<Fragment key={k}><dt className="text-gray-500">{k}</dt><dd className="text-gray-200">{v}</dd></Fragment>))}</dl>
}

function AssetDetail({ id, level, onOpen, onLineage }) {
  const x = assetById(id)
  if (!x) return <p className="text-xs text-gray-500">Choose an asset in Browse to see its page.</p>
  const eff = effectiveClass(x)
  const derived = eff.cls !== x.class
  const ns = nsById(x.ns)
  const dep = DEPARTMENTS.find(d => d.id === departmentOf(x))
  const deps = x.deps.map(assetById)
  const runs = runsOf(x.id).slice(0, 5)
  const audit = AUDIT.filter(e => e.asset === x.id)
  return (
    <div className="space-y-4" data-testid="asset-detail">
      <div>
        <h2 className="text-lg font-bold text-white flex items-center gap-2 flex-wrap">{x.name} <KindChip kind={x.kind} /> <ClassChip cls={eff.cls} derived={derived} /></h2>
        <p className="text-xs text-gray-400 mt-1">{x.description}</p>
        <p className="cc-text-meta text-gray-500 mt-1">{ORG.name} / {dep.name} / {ns.name} / {x.name}</p>
      </div>
      <Collapsible title="Overview" testid="cc-prev-overview">
        <Facts rows={[
          ['Owner', x.owner || <span className="text-amber-300">unowned (no accountable person)</span>],
          ['Version', x.version],
          ['Approval', <Approval state={x.approval} />],
          ['Classification', <span className="inline-flex gap-1 flex-wrap items-center">
            <ClassChip cls={eff.cls} derived={derived} />{x.tags.map(t => <Chip key={t}>{t}</Chip>)}</span>],
          ['Why this class', derived
            ? `Own label is ${x.class || 'unclassified'}, but it depends on ${eff.via.name} (${eff.cls}). The strictest class of the asset and its dependencies applies.`
            : `Own label is ${x.class || 'unclassified'}; no dependency is stricter.${x.class ? '' : ' Unclassified assets are treated as the department default until labelled.'}`],
          ['Bound workspaces', (x.workspaces || []).length ? x.workspaces.join(', ') : 'none'],
        ]} />
        {eff.via && <button type="button" className={`${BTN} mt-3`} onClick={() => onLineage(x.id)}>Show dependency path</button>}
      </Collapsible>
      <Collapsible title="Grants" testid="cc-prev-grants" count={grantsOf(x).length}>
        <table className="w-full text-xs"><thead><tr><th className={TH}>Who</th><th className={TH}>Level</th><th className={TH}>Comes from</th></tr></thead>
          <tbody>{grantsOf(x).map((g, i) => (
            <tr key={i} className="border-t border-white/5"><td className={TD}>{g.who}</td><td className={`${TD} font-mono`}>{g.level}</td>
              <td className={TD}><Chip tone={g.inherited ? 'border-white/20 text-gray-400' : 'border-cyan-400/40 text-cyan-300'}>{g.inherited ? 'inherited' : 'direct'}</Chip> <span className="text-gray-400">{g.from}</span></td></tr>
          ))}</tbody></table>
      </Collapsible>
      <Collapsible title="Dependencies" testid="cc-prev-deps" count={deps.length}>
        {deps.length ? <ul className="space-y-1 text-xs">{deps.map(d => (
          <li key={d.id} className="flex items-center gap-2">{visibleAt(d, level)
            ? <><KindChip kind={d.kind} /><AssetLink id={d.id} onOpen={onOpen} /><ClassChip cls={d.class} /></>
            : <><Chip tone="border-white/20 text-gray-500">hidden</Chip><span className="text-gray-500">A dependency you cannot see</span></>}</li>
        ))}</ul> : <p className="text-xs text-gray-500">Depends on nothing.</p>}
      </Collapsible>
      <Collapsible title="Used by" testid="cc-prev-usedby" count={usedBy(x.id).length}>
        {usedBy(x.id).length ? <ul className="space-y-1 text-xs">{usedBy(x.id).filter(u => visibleAt(u, level)).map(u => (
          <li key={u.id} className="flex items-center gap-2"><KindChip kind={u.kind} /><AssetLink id={u.id} onOpen={onOpen} /></li>))}</ul>
          : <p className="text-xs text-gray-500">Nothing in view uses this asset.</p>}
      </Collapsible>
      <Collapsible title="Recent runs" testid="cc-prev-runs" count={runs.length}>
        {runs.length ? <table className="w-full text-xs"><tbody>{runs.map(r => (
          <tr key={r.id} className="border-t border-white/5"><td className={`${TD} font-mono text-cyan-300`}>{r.id}</td><td className={`${TD} text-gray-400`}>{r.when}</td>
            <td className={TD}>{r.outcome}</td><td className={`${TD} text-gray-500`}>{r.asset === x.id ? 'ran this agent' : `via ${r.asset}`}</td></tr>))}</tbody></table>
          : <p className="text-xs text-gray-500">No recorded runs.</p>}
      </Collapsible>
      <Collapsible title="Audit trail" testid="cc-prev-audit" count={audit.length} defaultOpen={false}>
        {audit.length ? <ol className="space-y-2 text-xs">{audit.map((e, i) => (
          <li key={i} className="border-l border-white/15 pl-3"><div className="text-gray-200">{e.action}</div>
            <div className="text-gray-500">{e.when} · {e.actor} · {e.reason}</div></li>))}</ol>
          : <p className="text-xs text-gray-500">No sample entries for this asset.</p>}
      </Collapsible>
    </div>
  )
}

// ── 3. Dependencies (lineage) ──
const NODE_W = 150
const NODE_H = 34
const COLS = [12, 215, 418, 621]
function layout(agent, level) {
  const runs = runsOf(agent.id).filter(r => r.asset === agent.id).slice(0, 4)
  const direct = agent.deps.map(assetById)
  const second = []
  const edges = []
  direct.forEach(d => d.deps.forEach(s => { if (!second.find(n => n.id === s)) second.push(assetById(s)); edges.push([d.id, s]) }))
  const colNodes = [
    runs.map(r => ({ id: r.id, run: true, label: r.id })),
    [{ id: agent.id, asset: agent }],
    direct.map(d => ({ id: d.id, asset: d })),
    second.map(d => ({ id: d.id, asset: d })),
  ]
  const rows = Math.max(...colNodes.map(c => c.length))
  const h = rows * 48 + 24
  const pos = {}
  colNodes.forEach((c, ci) => c.forEach((n, i) => {
    const gap = h / c.length
    pos[n.id] = { x: COLS[ci], y: gap * i + gap / 2 - NODE_H / 2 }
    n.hidden = !!n.asset && !visibleAt(n.asset, level)
  }))
  runs.forEach(r => edges.push([r.id, agent.id]))
  direct.forEach(d => edges.push([agent.id, d.id]))
  return { colNodes, pos, edges: edges.filter(([f, t]) => pos[f] && pos[t]), h }
}

function Lineage({ agentId, level, onPick, onOpen }) {
  const agents = ASSETS.filter(x => x.kind === 'agent' && visibleAt(x, level))
  const agent = assetById(agentId)
  if (!agent || agent.kind !== 'agent' || !visibleAt(agent, level)) return <p className="text-xs text-gray-500">Pick an agent.</p>
  const { colNodes, pos, edges, h } = layout(agent, level)
  const eff = effectiveClass(agent)
  const isRestricted = (id) => { const x = assetById(id); return !!x && x.class === 'restricted' && visibleAt(x, level) }
  const heads = ['Runs that used it', 'Agent', 'Direct dependencies', 'Their dependencies']
  return (
    <div className="space-y-3" data-testid="lineage">
      <div className="flex items-center gap-2 text-xs flex-wrap">
        <label htmlFor="cc-prev-agent" className="text-gray-400">Agent</label>
        <select id="cc-prev-agent" className="bg-white/5 border border-white/20 rounded px-2 py-1 text-xs text-gray-200" value={agent.id} onChange={e => onPick(e.target.value)}>
          {agents.map(x => <option key={x.id} value={x.id}>{x.name}</option>)}
        </select>
        <ClassChip cls={eff.cls} derived={eff.cls !== agent.class} />
      </div>
      {eff.via && <p className="text-xs text-red-300" data-testid="lineage-raise">Class raised to {eff.cls}: this agent reaches <strong>{eff.via.name}</strong> ({eff.via.class}). Highlighted in red below.</p>}
      <div className="overflow-x-auto">
        <svg viewBox={`0 0 ${COLS[3] + NODE_W + 12} ${h + 22}`} className="w-full min-w-[640px]" role="group" aria-label={`Dependency graph of ${agent.name}`}>
          <g transform="translate(0 22)">
            {edges.map(([f, t], i) => {
              const A = pos[f]; const B = pos[t]
              const risky = isRestricted(t) && eff.via
              return <path key={i} d={`M${A.x + NODE_W} ${A.y + NODE_H / 2} C ${A.x + NODE_W + 30} ${A.y + NODE_H / 2}, ${B.x - 30} ${B.y + NODE_H / 2}, ${B.x} ${B.y + NODE_H / 2}`}
                fill="none" strokeWidth={risky ? 2 : 1} className={risky ? 'stroke-red-400' : 'stroke-gray-500/60'} />
            })}
            {colNodes.map((col, ci) => col.map(n => {
              const p = pos[n.id]
              const x = n.asset
              const risky = x && !n.hidden && isRestricted(n.id)
              const cls = n.hidden ? 'stroke-gray-500 fill-transparent' : risky ? 'stroke-red-400 fill-red-400/10' : n.id === agent.id ? 'stroke-cyan-400 fill-cyan-400/10' : 'stroke-gray-500 fill-transparent'
              const label = n.run ? n.label : n.hidden ? 'Hidden (no access)' : x.name
              const open = x && !n.hidden ? () => onOpen(x.id) : undefined
              return (
                <g key={`${ci}-${n.id}`} transform={`translate(${p.x} ${p.y})`} role={open ? 'button' : 'img'} tabIndex={open ? 0 : undefined}
                  aria-label={n.run ? `Run ${n.label}` : n.hidden ? 'Hidden dependency, you cannot see it' : `${KIND_LABEL[x.kind]} ${x.name}${risky ? ', restricted' : ''}`}
                  onClick={open} onKeyDown={open ? (e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open() } }) : undefined} className={open ? 'cursor-pointer' : ''}>
                  <rect width={NODE_W} height={NODE_H} rx="6" strokeWidth={risky ? 2 : 1} strokeDasharray={n.hidden ? '4 3' : undefined} className={cls} />
                  <text x="8" y="14" className={`fill-current ${n.hidden ? 'text-gray-500' : 'text-gray-100'}`} fontSize="11">{label.length > 22 ? `${label.slice(0, 21)}…` : label}</text>
                  <text x="8" y="27" className="fill-current text-gray-500" fontSize="9">{n.run ? 'run' : n.hidden ? 'restricted view' : `${KIND_LABEL[x.kind]} · ${x.class || 'unclassified'}`}</text>
                </g>
              )
            }))}
            {heads.map((t, i) => <text key={t} x={COLS[i]} y={-8} className="fill-current text-gray-500" fontSize="10">{t}</text>)}
          </g>
        </svg>
      </div>
      <p className="cc-text-meta text-gray-500">Every edge in the real catalog cites the run ids it was built from; a node you cannot see is shown as hidden, never named or counted. Switch the level above to Organization to reveal it.</p>
    </div>
  )
}

// ── 4. Classification ──
function Classification({ level, onOpen }) {
  const assets = filterByLevel(ASSETS, level)
  const s = classificationStats(assets)
  const evidence = {
    gdpr: [['Assets classified', `${s.classifiedPct}%`, s.classifiedPct >= 90], ['PII assets', `${s.tagged.pii}`, true], ['Unowned assets', `${s.unowned}`, s.unowned === 0]],
    hipaa: [['PHI assets', `${s.tagged.phi}`, true], ['Agents using restricted assets', `${s.agentsOnRestricted.length}`, s.agentsOnRestricted.length === 0]],
    soc2: [['Assets with an owner', `${s.ownedPct}%`, s.ownedPct >= 95], ['Lineage coverage', `${s.lineagePct}%`, s.lineagePct >= 80]],
  }
  return (
    <div className="space-y-4" data-testid="classification">
      <Collapsible title="Tag vocabulary" summary="One class per asset, plus any data tags">
        <div className="space-y-2 text-xs">
          <div className="flex items-center gap-2 flex-wrap"><span className="w-20 text-gray-500">class</span>{CLASSES.map(c => <ClassChip key={c} cls={c} />)}<span className="text-gray-500">strictest wins down the hierarchy and across dependencies</span></div>
          <div className="flex items-center gap-2 flex-wrap"><span className="w-20 text-gray-500">data</span>{DATA_TAGS.map(t => <Chip key={t}>{t}</Chip>)}<span className="text-gray-500">pii, phi, pci describe what the data holds</span></div>
        </div>
      </Collapsible>
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3" data-testid="class-counts">
        {[...CLASSES.map(c => [c, s.byClass[c]]), ['unclassified', s.unclassified]].slice(0, 4).map(([k, v]) => (
          <div key={k} className="border border-white/10 rounded-lg p-3"><div className="text-xl font-bold text-gray-100">{v}</div><ClassChip cls={k === 'unclassified' ? null : k} /></div>))}
        <div className="border border-amber-400/30 rounded-lg p-3"><div className="text-xl font-bold text-amber-300" data-testid="unclassified-count">{s.unclassified}</div><div className="cc-text-meta text-gray-400">unclassified</div></div>
        <div className="border border-amber-400/30 rounded-lg p-3"><div className="text-xl font-bold text-amber-300" data-testid="unowned-count">{s.unowned}</div><div className="cc-text-meta text-gray-400">unowned</div></div>
      </div>
      <Collapsible title="Compliance evidence these feed" summary="Computed from catalog facts, not a questionnaire">
        <div className="grid gap-3 md:grid-cols-3">
          {FRAMEWORKS.map(f => (
            <div key={f.id} className="border border-white/10 rounded-lg p-3 space-y-1.5" data-testid={`fw-${f.id}`}>
              <Chip tone="border-cyan-400/40 text-cyan-300">{f.label}</Chip>
              {evidence[f.id].map(([k, v, ok]) => (
                <div key={k} className="flex justify-between text-xs gap-2"><span className="text-gray-400">{k}</span><span className={ok ? 'text-emerald-300' : 'text-amber-300'}>{v} {ok ? 'ok' : 'needs work'}</span></div>))}
            </div>))}
        </div>
        {s.agentsOnRestricted.length > 0 && <p className="text-xs text-gray-400 mt-3">Agents using restricted assets: {s.agentsOnRestricted.map((x, i) => <span key={x.id}>{i ? ', ' : ''}<AssetLink id={x.id} onOpen={onOpen} /></span>)}</p>}
      </Collapsible>
      <Collapsible title="Assets by class" count={assets.length}>
        <div className="overflow-x-auto"><table className="w-full text-xs"><thead><tr><th className={TH}>Asset</th><th className={TH}>Own label</th><th className={TH}>Effective</th><th className={TH}>Data tags</th><th className={TH}>Owner</th></tr></thead>
          <tbody>{[...assets].sort((p, q) => CLASSES.indexOf(q.class) - CLASSES.indexOf(p.class)).map(x => {
            const e = effectiveClass(x)
            return <tr key={x.id} className="border-t border-white/5"><td className={TD}><AssetLink id={x.id} onOpen={onOpen} /></td><td className={TD}><ClassChip cls={x.class} /></td>
              <td className={TD}><ClassChip cls={e.cls} derived={e.cls !== x.class} /></td><td className={TD}>{x.tags.join(', ') || <span className="text-gray-500">none</span>}</td>
              <td className={`${TD} ${x.owner ? '' : 'text-amber-300'}`}>{x.owner || 'unowned'}</td></tr>
          })}</tbody></table></div>
      </Collapsible>
    </div>
  )
}

const TABS = [['browse', 'Browse'], ['asset', 'Asset'], ['lineage', 'Dependencies'], ['classification', 'Classification']]

export default function ContextCatalogPreview() {
  const [tab, setTab] = useState('browse')
  const [level, setLevel] = useState('org')
  const [query, setQuery] = useState('')
  const [assetId, setAssetId] = useState('support-triage')
  const [agentId, setAgentId] = useState('support-triage')
  const open = (id) => { setAssetId(id); setTab('asset') }
  const lineage = (id) => { const x = assetById(id); if (x && x.kind === 'agent') setAgentId(id); setTab('lineage') }
  const kindCounts = KINDS.map(k => [k, filterByLevel(ASSETS, level).filter(x => x.kind === k).length])
  const levelLabel = LEVELS.find(l => l.id === level).label
  return (
    <div className="space-y-4" data-testid="context-catalog-preview">
      <Banner />
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Context catalog</h1>} about="Everything an agent can use or run on, in one hierarchy: who owns it, who may use it, what it depends on and how sensitive it is."
        actions={<div role="search"><label className="sr-only" htmlFor="cc-prev-search">Search the catalog</label>
          <input id="cc-prev-search" type="search" placeholder="Search name, kind, owner, class" value={query} onChange={e => setQuery(e.target.value)}
            className="bg-white/5 border border-white/20 rounded px-2 py-1 text-xs text-gray-200 w-64 max-w-full" />
        </div>} />
      <div className="flex items-center gap-2 flex-wrap text-xs" role="group" aria-label="Looking at">
        <span className="text-gray-400">Looking at:</span>
        {LEVELS.map(l => <button key={l.id} type="button" aria-pressed={level === l.id} className={level === l.id ? BTN_ON : BTN} onClick={() => setLevel(l.id)}>{l.label}</button>)}
        <span className="text-gray-500">viewing as {VIEWER.name}, {DEPARTMENTS[0].name}</span>
      </div>
      <div className="flex gap-1.5 flex-wrap text-xs" aria-label="Kinds in view">{kindCounts.map(([k, n]) => <Chip key={k}><span aria-hidden="true">{KIND_ICON[k]}</span>{KIND_LABEL[k]} {n}</Chip>)}</div>
      <div role="tablist" aria-label="Context catalog views" className="flex gap-1 border-b border-white/10">
        {TABS.map(([id, label]) => (
          <button key={id} role="tab" type="button" id={`cc-prev-tab-${id}`} aria-selected={tab === id} aria-controls="cc-prev-panel"
            className={`px-3 py-1.5 text-xs border-b-2 ${tab === id ? 'border-cyan-400 text-cyan-300' : 'border-transparent text-gray-400 hover:text-gray-200'}`} onClick={() => setTab(id)}>{label}</button>))}
      </div>
      <div role="tabpanel" id="cc-prev-panel" aria-labelledby={`cc-prev-tab-${tab}`} aria-live="polite">
        {tab === 'browse' && <Browse level={level} query={query} onOpen={open} />}
        {tab === 'asset' && <AssetDetail id={assetId} level={level} onOpen={open} onLineage={lineage} />}
        {tab === 'lineage' && <Lineage agentId={agentId} level={level} onPick={setAgentId} onOpen={open} />}
        {tab === 'classification' && <Classification level={level} onOpen={open} />}
      </div>
      <p className="cc-text-meta text-gray-500">Level: {levelLabel}. Namespaces in sample: {NAMESPACES.length}. Sample data only.</p>
    </div>
  )
}
