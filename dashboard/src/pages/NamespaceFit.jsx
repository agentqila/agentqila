import { FIT_LOCAL_NOTE } from '../ds/namespaceConsole'
import { CATALOG_HINT, CATALOG_LABEL, catalogWord } from '../ds/terms'

// "How this fits" (Admin > Namespaces): the two trees of the enterprise model and how they connect. The governance tree says
// who works where; the resource tree says what exists and who may use it. Plain props, so it renders on its own.
// counts = {catalogs, namespaces, assets|null}; selected = {kind, name} | null; mode = 'local' | 'shared'.

const RULES = [
  ['Membership is not access', 'Being a member of a workspace says what you may do there, not what data you can read.'],
  ['Content access is separate and never delegated by role', 'A grant on a node is what opens content; no role hands it out.'],
  ['Policy resolves org > department > workspace > application > agent', 'Deny wins, and lower levels can only narrow what a higher level allows.'],
]

const W = 320
const H = 58
const PITCH = 78
const VW = 980
const LX = 20
const RX = VW - 20 - W
const ry = i => 34 + i * PITCH
const MONO = 'ui-monospace, monospace'

function Box({ x, y, title, sub, sub2, here, tag }) {
  return (
    <g data-testid={here ? 'fit-here' : undefined}>
      <rect x={x} y={y} width={W} height={H} rx="8" fill={here ? 'rgba(34,211,238,0.12)' : 'rgba(255,255,255,0.04)'}
        stroke={here ? 'rgb(34,211,238)' : 'rgba(255,255,255,0.14)'} strokeWidth={here ? 1.6 : 1} />
      <text x={x + 12} y={y + 20} fontSize="12" fontWeight="700" fill={here ? '#67e8f9' : '#e5e7eb'} fontFamily={MONO}>{title}</text>
      <text x={x + 12} y={y + 36} fontSize="9.5" fill="#9ca3af" fontFamily={MONO}>{sub}</text>
      {sub2 ? <text x={x + 12} y={y + 49} fontSize="9.5" fill="#9ca3af" fontFamily={MONO}>{sub2}</text> : null}
      {here ? <g><rect x={x + W - 84} y={y - 9} width="78" height="16" rx="8" fill="#0e7490" /><text x={x + W - 45} y={y + 2.5} fontSize="9" textAnchor="middle" fill="#ecfeff" fontFamily={MONO}>{tag}</text></g> : null}
    </g>
  )
}

function Edge({ d, label, lx, ly, anchor = 'start', dash }) {
  return (
    <g>
      <path d={d} fill="none" stroke="rgb(34,211,238)" strokeOpacity="0.75" strokeWidth="1.4" strokeDasharray={dash ? '5 4' : undefined} markerEnd="url(#fit-arrow)" />
      <text x={lx} y={ly} fontSize="10" textAnchor={anchor} fill="#67e8f9" fontFamily={MONO}>{label}</text>
    </g>
  )
}

export function FitDiagram({ counts, selected }) {
  const kind = selected && selected.kind
  const c = counts || {}
  const assets = c.assets === null || c.assets === undefined ? '…' : c.assets
  const left = [['Organization', 'the account'], ['Department', 'owns workspaces'], ['Workspace', 'members: admin · operator · viewer'],
    ['Application', 'runs under one workspace'], ['Agent', 'what an application runs']]
  const right = [['Organization', 'the account', '', false],
    [CATALOG_LABEL, `${c.catalogs ?? 0} here`, 'grants: Browse < Read < Content < Manage', kind === 'catalog'],
    ['Namespace', `${c.namespaces ?? 0} here · grants pass down`, "capped by the person's org role", kind === 'namespace'],
    ['Asset', `${assets} here · tools, MCP servers, skills,`, 'prompts, datasets, policies', false]]
  const wsMid = ry(2) + 20
  return (
    <svg viewBox={`0 0 ${VW} 440`} role="img" className="w-full min-w-[760px]" data-testid="fit-diagram"
      aria-label="Governance tree: organization, department, workspace, application, agent. Resource tree: organization, collection, namespace, asset. A workspace is bound to collections; a run belongs to a namespace and a workspace.">
      <defs>
        <marker id="fit-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M0,0 L10,5 L0,10 z" fill="rgb(34,211,238)" />
        </marker>
      </defs>
      <text x={LX} y="18" fontSize="11" fill="#9ca3af" fontFamily={MONO} letterSpacing="1">GOVERNANCE TREE · who works where</text>
      <text x={RX} y="18" fontSize="11" fill="#9ca3af" fontFamily={MONO} letterSpacing="1">RESOURCE TREE · what exists</text>
      {left.map(([t, s], i) => (
        <g key={t}>
          <Box x={LX} y={ry(i)} title={t} sub={s} />
          {i < 4 ? <path d={`M${LX + W / 2},${ry(i) + H} V${ry(i + 1)}`} stroke="rgba(255,255,255,0.25)" strokeWidth="1.2" /> : null}
        </g>
      ))}
      <text x={LX} y={ry(4) + H + 18} fontSize="9.5" fill="#6b7280" fontFamily={MONO}>People and Entra groups are members of a workspace.</text>
      {right.map(([t, s, s2, h], i) => (
        <g key={t}>
          <Box x={RX} y={ry(i)} title={t} sub={s} sub2={s2} here={h} tag="you are here" />
          {i < 3 ? <path d={`M${RX + W / 2},${ry(i) + H} V${ry(i + 1)}`} stroke="rgba(255,255,255,0.25)" strokeWidth="1.2" /> : null}
        </g>
      ))}
      {selected ? <text x={RX} y={ry(3) + H + 18} fontSize="10" fill="#67e8f9" fontFamily={MONO}>Selected: {selected.name}</text> : null}
      <text x={RX} y={ry(3) + H + (selected ? 34 : 18)} fontSize="9.5" fill="#6b7280" fontFamily={MONO}>People, groups and applications get grants on a node.</text>

      <Edge d={`M${LX + W},${wsMid - 8} H372 V${ry(1) + 29} H${RX - 2}`} label="bound to" lx={500} ly={ry(1) + 22} />
      <rect x="400" y="330" width="180" height="46" rx="8" fill="rgba(255,255,255,0.04)" stroke="rgba(255,255,255,0.14)" />
      <text x="412" y="349" fontSize="12" fontWeight="700" fill="#e5e7eb" fontFamily={MONO}>Run</text>
      <text x="412" y="365" fontSize="9.5" fill="#9ca3af" fontFamily={MONO}>links spend to both trees</text>
      <Edge d={`M400,353 H386 V${wsMid + 12} H${LX + W + 2}`} label="belongs to" lx={392} ly={316} dash />
      <Edge d={`M580,353 H594 V${ry(2) + 29} H${RX - 2}`} label="belongs to" lx={588} ly={316} anchor="end" dash />
    </svg>
  )
}

export default function FitPanel({ counts, selected, mode, onClose }) {
  return (
    <section className="glass-card p-4 space-y-3" data-testid="fit-panel" aria-label="How this fits">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="text-sm font-bold text-white">How this fits</h2>
          <p className="cc-text-label text-gray-500 font-mono">Two trees: who works where, and what exists. Two links join them. {`A ${catalogWord()} is ${CATALOG_HINT}.`}</p>
        </div>
        <button type="button" onClick={onClose} className="cc-text-label font-mono text-gray-500 hover:text-gray-300" data-testid="fit-close">Hide</button>
      </div>
      <div className="overflow-x-auto"><FitDiagram counts={counts} selected={selected} /></div>
      <ul className="grid gap-2 md:grid-cols-3 text-xs" data-testid="fit-rules">
        {RULES.map(([rule, why]) => (
          <li key={rule} className="rounded border border-white/5 bg-white/[0.02] p-2.5">
            <div className="font-bold text-gray-100">{rule}</div>
            <div className="text-gray-500 mt-0.5">{why}</div>
          </li>
        ))}
      </ul>
      {mode !== 'shared' ? <p className="cc-text-label text-amber-300/80 font-mono" data-testid="fit-local-note">{FIT_LOCAL_NOTE}</p> : null}
    </section>
  )
}
