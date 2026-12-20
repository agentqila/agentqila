import { useEffect, useState } from 'react'
import ScopeBar from '../components/ds/ScopeBar'
import InfoTip from '../components/ds/InfoTip'
import ScopedCompliance from './scoped/ScopedCompliance'
import { usePageScope } from '../components/ds/ScopePage'
import { isCounted, PAGE_SCOPE_VIEW } from '../ds/scopePages'
import { apiFetch } from '../api'
import { allVerified, storageBanner } from '../contentState'
import LoadingSkeleton from '../components/LoadingSkeleton'
import { AuditSearch, PostureTiles, useAuditTrail } from './compliance/ComplianceExtras'
import { ApprovalsPanel, CoveragePanel, EvidencePack, RetentionPanel } from './compliance/GovernancePanels'
import { privacyModel } from '../ds/settingsView'
import FrameworkReadiness from './compliance/FrameworkReadiness'
import PageFrame from '../components/ds/PageFrame'

/* Overall (as before), or what was stored and restored for one run, a few runs or one session (pages/scoped/ScopedCompliance.jsx). */
export default function Compliance() {
  const { scope, setScope } = usePageScope('7d')
  if (isCounted(scope)) return <ScopedCompliance scope={scope} setScope={setScope} />
  return (
    <div className="space-y-6">
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} search rangeNote="Overall figures cover every stored row; the audit search sets its own window." />
      <OverallCompliance />
    </div>
  )
}

function OverallCompliance() {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [verifyResult, setVerifyResult] = useState(null)
  const [verifying, setVerifying] = useState(false)
  const [storage, setStorage] = useState(null)
  const audit = useAuditTrail()

  useEffect(() => {
    async function load() {
      setLoading(true)
      try {
        const res = await apiFetch('/api/compliance')
        if (res.ok) setData(await res.json())
        const st = await apiFetch('/api/content-storage')
        if (st.ok) setStorage(await st.json())
      } catch (_) {}
      setLoading(false)
    }
    load()
  }, [])

  async function handleVerify() {
    setVerifying(true)
    try {
      const res = await apiFetch('/api/compliance/verify', { method: 'POST' })
      if (res.ok) setVerifyResult(await res.json())
    } catch (_) {}
    setVerifying(false)
  }

  function handleExport() {
    if (!data?.proofs) return
    const blob = new Blob([JSON.stringify(data.proofs, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `compliance-audit-${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    URL.revokeObjectURL(url)
  }

  if (loading) {
    return (
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Compliance</h1>}>
        <LoadingSkeleton rows={6} />
      </PageFrame>
    )
  }

  const proofs = data?.proofs || []
  const total = data?.total || 0

  const restorableCount = proofs.filter(p => p.restorable).length
  const failedCount = verifyResult ? verifyResult.failed : 0
  // Green only from a real verify result or when every stored row is restorable; grey when there is nothing to show.
  const allRestorable = allVerified(verifyResult, restorableCount, total)
  const neutral = !allRestorable && failedCount === 0
  const tone = allRestorable ? 'green' : neutral ? 'gray' : 'red'

  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white">Compliance</h1>}
      about={<>Governance in one place <InfoTip label="What this page holds">Governance in one place: posture, audit search, coverage, retention, approvals and evidence export, then the packet table.</InfoTip></>}
    >

      {storageBanner(storage) && (
        <div className="rounded-xl border border-cc-border p-3 text-xs text-gray-400">
          {storageBanner(storage)}{data && data.vault_key === false ? ' Restoring originals needs CC_ENCRYPTION_KEY on the dashboard.' : ''}
        </div>
      )}

      <PostureTiles storage={storage} compliance={data} audit={audit.rows} />
      <FrameworkReadiness />

      {/* Status banner */}
      <div className={`rounded-xl border p-4 flex items-center justify-between ${
        allRestorable
          ? 'bg-green-500/5 border-green-500/30'
          : neutral ? 'bg-white/[0.02] border-cc-border' : 'bg-red-500/5 border-red-500/30'
      }`}>
        <div className="flex items-center gap-3">
          <span className={`text-2xl ${tone === 'green' ? 'text-green-400' : tone === 'gray' ? 'text-gray-500' : 'text-red-400'}`}>
            {allRestorable ? '\u2713' : neutral ? '\u2013' : '\u2717'}
          </span>
          <div>
            <div className={`text-sm font-semibold ${tone === 'green' ? 'text-green-400' : tone === 'gray' ? 'text-gray-400' : 'text-red-400'}`}>
              {allRestorable ? `${restorableCount} of ${total} restorable through the vault` : neutral ? (total === 0 ? 'Nothing stored to check' : `${restorableCount} of ${total} restorable; press Verify All to check`) : `${failedCount} failed to restore`}
            </div>
            <div className="text-xs text-gray-500">
              {total} total records audited
            </div>
          </div>
        </div>

        {verifyResult && (
          <div className="text-xs text-gray-400">
            Last check: {verifyResult.verified} verified, {verifyResult.failed} failed{verifyResult.incomplete ? `, ${verifyResult.incomplete} incomplete` : ''}{verifyResult.reason ? ` \u2014 ${verifyResult.reason}` : ''}
          </div>
        )}
      </div>

      {/* Action buttons */}
      <div className="flex gap-3">
        <button
          onClick={handleVerify}
          disabled={verifying}
          className="px-4 py-2 bg-cc-accent hover:bg-blue-600 text-white text-sm rounded-lg transition-colors disabled:opacity-50"
        >
          {verifying ? 'Verifying...' : 'Verify All'}
        </button>
        <button
          onClick={handleExport}
          disabled={proofs.length === 0}
          className="px-4 py-2 bg-cc-surface-2 hover:bg-white/10 text-gray-300 text-sm rounded-lg border border-cc-border transition-colors disabled:opacity-50"
        >
          Export JSON
        </button>
      </div>

      {/* Audit table */}
      <div className="bg-cc-surface rounded-xl border border-cc-border overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-cc-border text-gray-500 text-xs">
                <th className="text-left px-4 py-3 font-medium">Packet ID</th>
                <th className="text-left px-4 py-3 font-medium">Source</th>
                <th className="text-right px-4 py-3 font-medium">Original Tokens</th>
                <th className="text-right px-4 py-3 font-medium">Compressed Tokens</th>
                <th className="text-left px-4 py-3 font-medium">Protection</th>
                <th className="text-center px-4 py-3 font-medium">Restorable</th>
                <th className="text-left px-4 py-3 font-medium">Timestamp</th>
              </tr>
            </thead>
            <tbody>
              {proofs.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-4 py-8 text-center text-gray-600">
                    {storageBanner(storage) || 'No compliance data available'}
                  </td>
                </tr>
              ) : (
                proofs.map((proof, i) => (
                  <tr key={i} className="border-b border-cc-border last:border-0 hover:bg-white/[0.02]">
                    <td className="px-4 py-3 text-gray-400 font-mono text-xs" title={proof.packet_id}>
                      {proof.packet_id.slice(0, 8)}...
                    </td>
                    <td className="px-4 py-3 text-gray-300 text-xs">{proof.source}</td>
                    <td className="px-4 py-3 text-right text-gray-400">
                      {proof.original_tokens.toLocaleString()}
                    </td>
                    <td className="px-4 py-3 text-right text-gray-400">
                      {proof.compressed_tokens.toLocaleString()}
                    </td>
                    <td className="px-4 py-3 text-xs text-gray-400">{proof.protection}</td>
                    <td className="px-4 py-3 text-center" title={proof.restore_note}>
                      {proof.restorable
                        ? <span className="text-green-400 text-sm">{'\u2713'}</span>
                        : <span className="text-red-400 text-sm">{'\u2717'}</span>
                      }
                    </td>
                    <td className="px-4 py-3 text-xs text-gray-500">
                      {proof.timestamp ? new Date(proof.timestamp).toLocaleString() : ''}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      <AuditSearch rows={audit.rows} loading={audit.loading} error={audit.error} />
      <CoveragePanel />
      <RetentionPanel storage={storage} privacy={privacyModel(storage, data)} />
      <ApprovalsPanel />
      <EvidencePack auditRows={audit.rows} auditError={audit.error} />
    </PageFrame>
  )
}
