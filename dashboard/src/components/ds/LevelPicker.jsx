import { useSearchParams } from 'react-router-dom'
import Alert from './Alert'
import InfoTip from './InfoTip'
import useLoad from './useLoad'
import { catalogApi } from '../../workspaceApi'
import { levelGroups, nodeFromSearch, selectedLevel, withNode } from '../../ds/registryView'

/* The level picker of the Context catalog page: Organization, Catalog or Namespace, each with Rust's subtitle ("12 assets in 3
   namespaces", GET /api/catalog/levels). The chosen node lives in the address (?node=) and scopes the health strip, the registry, the
   policy and the roll-up below it. The levels are a fixed set the server lists, so this is a dropdown, never typed. */
const SELECT = 'rounded border border-white/20 bg-[#0b1220] px-2 py-1 text-xs text-gray-200 max-w-full'

export default function LevelPicker() {
  const [params, setParams] = useSearchParams()
  const node = nodeFromSearch(`?${params.toString()}`)
  const [{ data, error }] = useLoad(() => catalogApi.levels(node), [node])
  const groups = levelGroups(data)
  const current = selectedLevel(data)
  const pick = (id) => setParams(new URLSearchParams(withNode(`?${params.toString()}`, id, data && data.default)), { replace: true })
  if (error && !groups.length) return <Alert>{error}</Alert>
  if (!groups.length) return null
  return <section aria-label="Level" data-testid="level-picker" className="flex flex-wrap items-end gap-3">
    <label className="cc-text-label text-gray-400 block">
      <span className="flex items-center gap-1">Level <InfoTip label="About the level">Look at the whole organization, one catalog or one namespace. The health tiles, the list of what your agents use and the policy follow the level you pick.</InfoTip></span>
      <select className={SELECT} value={current ? current.id : ''} onChange={(e) => pick(e.target.value)} data-testid="level-select">
        {groups.map((g) => <optgroup key={g.level} label={g.label}>
          {g.options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</optgroup>)}
      </select></label>
    {current ? <p className="cc-text-meta text-gray-300 font-mono" data-testid="level-subtitle" aria-live="polite">{current.line}</p> : null}
  </section>
}
