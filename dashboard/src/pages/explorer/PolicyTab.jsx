import { useMemo } from 'react'
import { useSearchParams } from 'react-router-dom'
import EffectivePolicy from '../../components/ds/EffectivePolicy'
import EmptyState from '../../components/ds/EmptyState'
import Alert from '../../components/ds/Alert'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import { catalogApi } from '../../workspaceApi'
import { policyAssets, nodeFromSearch, KIND_LABELS } from '../../ds/registryView'

// The Policy tab of the Context catalog: the effective policy of one registered asset (read only, from Rust's effective_policy),
// the asset chosen from the registered rows of "What my agents use". The chosen asset is kept in the address (?asset=).
const SELECT = 'rounded border border-white/20 bg-[#0b1220] px-2 py-1 text-xs text-gray-200'

export default function PolicyTab() {
  const [params, setParams] = useSearchParams()
  const node = nodeFromSearch(`?${params.toString()}`)
  const [{ data, loading, error }] = useLoad(() => catalogApi.registry('', node), [node])
  const assets = useMemo(() => policyAssets(data && data.rows), [data])
  const asked = params.get('asset') || ''
  const current = assets.find((a) => a.id === asked) || assets[0] || null
  const pick = (id) => { const p = new URLSearchParams(params); p.set('asset', id); setParams(p, { replace: true }) }
  return <div className="space-y-4" data-testid="catalog-policy">
    <header className="space-y-1">
      <div className="flex items-center gap-2"><h2 className="text-base font-bold text-white">Policy</h2>
        <InfoTip label="About policy">Each value shows where it comes from and whether a higher level locks it.</InfoTip></div>
      <p className="cc-text-label text-gray-400">{current ? `Effective policy for: ${current.name}` : 'Effective policy of a registered asset.'}</p>
    </header>
    {error ? <Alert>{error}</Alert> : null}
    {assets.length ? <label className="cc-text-label text-gray-400 block">Asset <select className={SELECT} value={current ? current.id : ''} onChange={(e) => pick(e.target.value)} data-testid="policy-asset">
      {assets.map((a) => <option key={a.id} value={a.id}>{`${a.name} (${KIND_LABELS[a.kind] || a.kind})`}</option>)}</select></label> : null}
    {current ? <EffectivePolicy key={current.id} assetId={current.id} />
      : loading && !data ? <div className="cc-text-label text-cyan-400 font-mono animate-pulse">Loading…</div>
        : <EmptyState title="No registered asset yet" body="Policy is read per registered asset. Register what your agents use, then its effective policy shows here." />}
  </div>
}
