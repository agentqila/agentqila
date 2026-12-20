import { useCallback, useEffect, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { NavLink } from 'react-router-dom'
import { NoData, NoCell, Pill, Section, DisabledAction, Seg, TH, TD, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { EDIT_DISABLED } from '../../ds/settingsView'
import { apiFetch } from '../../api'
import { mergeInstance } from '../../ds/instanceSettings'
import InstanceSettingEditor from './InstanceSettingEditor'
import PresetPicker from './PresetPicker'
import { CONFIG_LEVELS, LEVEL_LABEL, LEVEL_ORDER_TEXT, LEVEL_REASON, fileItems, levelCounts, levelItems, matrixRows, sourceLabel } from '../../ds/configLevels'

// The wireframe's 'Configuration by level': a level picker, the settings of that level with their source and ceiling
// rule, the setting-by-level matrix, config as code, and the changes made here. The safe instance settings are editable
// (GET/PUT/DELETE /api/settings/instance); everything else stays read only with the reason.
export default function ConfigByLevel({ data }) {
  const isAdmin = useIsAdmin()
  const [level, setLevel] = useState('Instance')
  const [inst, setInst] = useState({})
  const load = useCallback(() => apiFetch('/api/settings/instance', { keepSession: true }).then(r => (r.ok ? r.json() : null)).then(b => setInst(mergeInstance(b))).catch(() => setInst({})), [])
  useEffect(() => { if (isAdmin) load() }, [isAdmin, load])
  const items = data.items || []
  const counts = levelCounts(items)
  const here = levelItems(items, level)
  const matrix = matrixRows(items)
  const locked = fileItems(items)
  return (
    <div className="space-y-4" data-testid="config-by-level">
      <Section title="Where is this set" testid="config-picker"
        hint="Pick a level to see what you can set there and what you inherit."
        guide={{ answers: 'Where is each setting decided, and can I change it here?', watch: 'a setting locked above you, or set in the file instead of the UI', action: { label: 'Open the Change log', to: '/settings/audit/changes' } }}>
        <Seg label="" value={level} onChange={setLevel} options={CONFIG_LEVELS.map(l => ({ id: l.id, label: `${l.label} (${counts[l.id]})` }))} />
        <div className="cc-text-label text-gray-500 font-mono">{LEVEL_ORDER_TEXT} Viewing: {LEVEL_LABEL[level]}.</div>
      </Section>

      <Section title={level === 'Instance' ? 'Instance (this process)' : `${LEVEL_LABEL[level]} level`} testid={`level-${level}`}
        hint={level === 'Instance' ? 'Locked rows are set by environment variable or file.' : undefined}
        guide={{ answers: level === 'Instance' ? 'How is this process configured?' : 'What is decided at this level?', watch: level === 'Instance' ? 'a path or port that differs between environments' : 'a setting that is narrower than its ceiling', healthy: true }}>
        {level === 'Instance' ? <PresetPicker inst={inst} onSaved={b => { setInst(mergeInstance(b)) }} /> : null}
        {!here.length ? (
          <div className="space-y-1"><div className="text-xs text-gray-400 font-mono">No settings are reported at the {LEVEL_LABEL[level]} level.{LEVEL_REASON[level] ? ` ${LEVEL_REASON[level]}` : ''}</div><NoData id="set.levels" /></div>
        ) : here.map(i => (
          <div key={i.name} className="rounded-lg border border-white/10 p-2.5 text-xs font-mono space-y-1" data-testid="config-card">
            <div className="flex items-center gap-2 flex-wrap"><b className="text-white">{i.label}</b><span className="cc-text-label text-gray-500">natural level: {LEVEL_LABEL[i.level] || i.level}</span><Pill tone={/^cc\.config/.test(i.source) ? 'warn' : 'plain'}>{sourceLabel(i.source)}</Pill></div>
            <div className="text-gray-200">{inst[i.name] ? <>{inst[i.name].value}{inst[i.name].source ? <span className="cc-text-label text-gray-500"> ({sourceLabel(inst[i.name].source === 'ui' ? 'UI' : inst[i.name].source)})</span> : null}</> : i.value}</div>
            <div className="cc-text-label text-gray-500">Level ceiling <InfoTip label="Ceiling rule">Ceiling rule: this level sets the ceiling; levels below can only narrow it, never widen it.</InfoTip></div>
            <div className="flex items-center gap-3 flex-wrap">
              {i.to ? <NavLink to={i.to} className="text-cyan-300 hover:underline">Open page →</NavLink> : null}
              {inst[i.name] ? <InstanceSettingEditor item={inst[i.name]} onSaved={b => setInst(mergeInstance(b))} /> : <DisabledAction label="Change" reason={isAdmin ? EDIT_DISABLED : MANAGE_REASON} />}
            </div>
          </div>))}
      </Section>

      <Section title="Setting by level" testid="config-matrix"
        guide={{ answers: 'At which levels can each setting be set?', watch: 'a setting with only one level and no owner', healthy: true }}>
        {!matrix.length ? <div className="text-xs text-gray-500 font-mono">No settings read.</div> : (
          <div className="overflow-x-auto"><table className="w-full text-xs font-mono min-w-[40rem]">
            <thead><tr><th className={TH}>Setting</th>{CONFIG_LEVELS.map(l => <th key={l.id} className={TH}>{l.label}</th>)}</tr></thead>
            <tbody>{matrix.map(r => (
              <tr key={r.name} className="border-t border-white/5 text-gray-300"><td className={TD}>{r.name}</td>{r.cells.map((c, i) => <td key={i} className={`${TD} ${c === 'Sets here' ? 'text-white' : 'text-gray-600'}`}>{c}</td>)}</tr>))}</tbody>
          </table></div>)}
        <div className="cc-text-label text-gray-600 font-mono">Ceiling and "Sets here" <InfoTip label="About ceiling and Sets here">Ceiling = the highest level that sets it; levels below can only narrow. "Sets here" marks where the setting is decided today. Which other levels may narrow it is not declared by the backend.</InfoTip></div>
        <NoData id="set.matrix" compact />
      </Section>

      <Section title="Config as code: cc.config.json" testid="config-code"
        guide={{ answers: 'Which values come from the file and which from the UI?', watch: 'a UI value hidden by a file value', action: { label: 'Open the Change log', to: '/settings/audit/changes' } }}>
        <div className="text-xs text-gray-300 font-mono">Precedence <InfoTip label="Precedence order">Precedence, highest first: 1. file value (locks the setting in the UI) 2. UI value 3. default. A file value can still only narrow what a higher level allows.</InfoTip></div>
        <div className="text-xs text-gray-300 font-mono">File on this install: <b>{data.config_file}</b>.</div>
        {!locked.length ? <div className="text-xs text-gray-500 font-mono">No setting is currently taken from the file.</div> : locked.map(i => (
          <div key={i.name} className="text-xs font-mono text-gray-300 border-t border-white/5 py-1">{i.label}: <b>{i.value}</b> <Pill tone="warn">locked by the file</Pill></div>))}
      </Section>

      <Section title="Changes made here (also in the Change log)" testid="config-log"
        guide={{ answers: 'Who changed what, and can I undo it?', watch: 'a change with no reason', action: { label: 'Open the Change log', to: '/settings/audit/changes' } }}>
        <NoData id="set.log" />
        <NoCell id="set.edit" label="Editing a setting here: not available" />
      </Section>
    </div>
  )
}
