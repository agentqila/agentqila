import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import Alert from '../../components/ds/Alert'
import EmptyState from '../../components/ds/EmptyState'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import { PageHeader } from './common'
import { AttestDialog, Chip, ScopeGate } from './ComplianceFrameworks'
import { adminModeOf } from '../../ds/adminLayout'
import { refusalLine, whenText } from '../../ds/frameworksView'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import { useIsAdmin } from '../../components/ds/Wf'
import { POSTURE_TITLE, criterionChip, enableAction, enableConfirm, enableDoneWords, enableFailWords, evidenceLine, fixTarget, groupByArea, postureState, riskCards, riskTags, riskTally, tallyLine } from '../../ds/agenticPosture'

// Admin console > Agentic security posture (Security, data and compliance). A criteria-based check, NOT a compliance framework: the OWASP
// Top 10 for Agentic Applications is a risk list, not a standard to comply with. The Rust core (cc-compliance posture) decides every
// criterion status and every risk status; this page renders `GET /api/posture/agentic` and sends an attestation for the criteria that
// need a person. Wording: Covered / Partial / Gap / Not assessed. Nothing is colour-only: every chip carries its words.

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-400'
const LINK = 'text-cyan-300 hover:text-cyan-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-400'

async function send(method, path, body) {
  try {
    const r = await apiFetch(path, { method, keepSession: true, headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
    let data = {}
    try { data = await r.json() } catch { data = {} }
    return { status: r.status, data }
  } catch {
    return { status: 0, data: { error: 'The request failed.' } }
  }
}

function RiskTag({ id }) {
  return <span className="inline-block px-1.5 py-0.5 rounded border border-white/15 text-gray-300 cc-text-meta" data-testid="risk-tag" title={`OWASP agentic risk ${id}`}>{id}</span>
}

function CriteriaTable({ groups, mode, onAttest, settings, canWrite, onEnable }) {
  return (
    <div className="space-y-4" data-testid="posture-criteria">
      {groups.map(g => (
        <div key={g.id} data-testid={`posture-area-${g.id}`}>
          <h3 className="text-xs font-bold text-white mb-1">{g.title}</h3>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[56rem] table-fixed text-xs text-left" aria-label={`${g.title} criteria`}>
              <colgroup><col className="w-28" /><col className="w-[34%]" /><col className="w-[26%]" /><col className="w-36" /><col /></colgroup>
              <thead className="text-gray-400">
                <tr><th scope="col" className="py-2 pr-3">Status</th><th scope="col" className="pr-3">Criterion</th><th scope="col" className="pr-3">Evidence</th><th scope="col" className="pr-3">Risks</th><th scope="col"><span className="sr-only">Action</span></th></tr>
              </thead>
              <tbody>
                {g.rows.map(c => {
                  const st = criterionChip(c.status)
                  const link = fixTarget(c, mode)
                  const en = enableAction(c, c.enable && settings ? settings[c.enable.setting] || null : null, canWrite)
                  return (
                    <tr key={c.id} className="border-t border-white/5 align-top" data-testid={`criterion-${c.id}`}>
                      <td className="py-2 pr-3"><Chip tone={st.tone} testid="criterion-status">{st.label}</Chip></td>
                      <td className="pr-4"><span className="text-gray-100 font-medium">{c.statement}</span><br /><span className="text-gray-400">{c.why}</span>
                        {c.attestation && c.attestation.note ? <><br /><span className="text-gray-500">By {c.attestation.by}: {c.attestation.note}</span></> : null}</td>
                      <td className="pr-4 text-gray-400 font-mono break-words" data-testid="criterion-evidence">{evidenceLine(c)}</td>
                      <td className="pr-3"><span className="flex flex-wrap gap-1">{riskTags(c).map(r => <RiskTag key={r} id={r} />)}</span></td>
                      <td className="space-y-1">
                        {c.check === 'manual' ? <button type="button" className={BTN} onClick={() => onAttest(c)} data-testid="criterion-attest">{c.status === 'attested' ? 'Attest again' : 'Attest'}</button> : null}
                        {en.show ? <button type="button" className={BTN} onClick={() => onEnable(c)} aria-label={`${c.enable.label || 'Turn on'} (${en.applies === 'restart' ? 'applies after a restart' : 'applies right away'})`} data-testid="criterion-enable">{en.label}</button> : null}
                        {en.why ? <span className="block text-gray-400" data-testid="criterion-enable-why">{en.why}</span> : null}
                        {link ? <Link to={link.to} className={`block ${LINK}`} data-testid="criterion-fix">Fix it: {link.label}</Link> : null}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      ))}
    </div>
  )
}

function RiskGrid({ cards }) {
  return (
    <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" aria-label="The ten agentic risks" data-testid="posture-risks">
      {cards.map(c => (
        <li key={c.id} className="glass-card p-3 flex flex-col gap-1.5 h-44 overflow-hidden" data-testid={`risk-card-${c.id}`}>
          <div className="flex items-start justify-between gap-2">
            <h3 className="text-xs font-bold text-white min-w-0 truncate" title={`${c.id} ${c.title}`}>{c.id} {c.title}</h3>
            <Chip tone={c.chip.tone} testid="risk-chip">{c.chip.label}</Chip>
          </div>
          <p className="text-xs text-gray-300" data-testid="risk-line">{c.line}</p>
          <ul className="text-xs text-gray-400 space-y-0.5 overflow-hidden" aria-label={`Criteria behind ${c.id}`}>
            {c.drivers.slice(0, 3).map(d => <li key={d.id} className="truncate" title={d.statement}>{criterionChip(d.status).label}: {d.statement}</li>)}
            {c.drivers.length > 3 ? <li className="text-gray-500">and {c.drivers.length - 3} more</li> : null}
          </ul>
        </li>
      ))}
    </ul>
  )
}

/** The page body from plain props (the tests render it for each state). */
export function AgenticPostureView({ data, err, notice, busy, mode, attest, onRetry, onAttest, onCloseAttest, onSubmitAttest, onDismiss,
  settings = null, canWrite = false, enabling = null, onEnable = () => {}, onCloseEnable = () => {}, onConfirmEnable = async () => {} }) {
  const confirm = enabling ? enableConfirm(enabling, settings && enabling.enable ? settings[enabling.enable.setting] : null) : null
  const state = postureState({ data, err })
  const cards = state === 'ready' ? riskCards(data) : []
  return (
    <div className="space-y-4" data-testid="account-agentic-posture">
      <PageHeader title={POSTURE_TITLE} about={<>
        <span className="block" data-testid="posture-source">{data ? data.source_note : 'Mapped to the OWASP Top 10 for Agentic Applications 2026 (paraphrased from the OWASP GenAI Security Project landing page; verify against the official document)'}</span>
        <span className="block mt-1 text-gray-400" data-testid="posture-not-compliance">
          The OWASP list is a risk taxonomy, not a standard you comply with, so this is a posture check against concrete criteria, not a compliance framework. Every attestation is written to the <Link to={mode === 'plain' ? '/admin/audit' : '/account/audit'} className={LINK}>audit log</Link>.
        </span>
      </>} />
      {notice ? <Alert tone={notice.tone} testid="posture-notice" onDismiss={onDismiss}>{notice.text}</Alert> : null}
      {state === 'error' ? <Alert tone="error" title="Could not load the posture check" testid="posture-error" action={<button type="button" className={BTN} onClick={onRetry}>Retry</button>}>{err}</Alert> : null}
      {state === 'loading' ? <div data-testid="posture-loading" aria-busy="true"><LoadingSkeleton rows={6} /></div> : null}
      {state === 'empty' ? <EmptyState title="No criteria" body="No posture criteria are available in this build." testid="posture-empty" /> : null}
      {state === 'ready' ? (
        <>
          <section className="glass-card p-4 space-y-3" aria-label="Criteria" data-testid="posture-criteria-section">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <h2 className="text-sm font-bold text-white">Criteria</h2>
              <span className="text-xs text-gray-400">Checked {whenText(data.scanned_at)}. {data.counts.met} met, {data.counts.attested} attested, {data.counts.partly_met} partly met, {data.counts.not_met + data.counts.not_attested} not met or not attested, {data.counts.not_assessed} not assessed.</span>
            </div>
            <CriteriaTable groups={groupByArea(data)} mode={mode} onAttest={onAttest} settings={settings} canWrite={canWrite} onEnable={onEnable} />
          </section>
          <section className="glass-card p-4 space-y-3" aria-label="Risks" data-testid="posture-risks-section">
            <div className="flex items-start justify-between gap-2 flex-wrap">
              <div>
                <h2 className="text-sm font-bold text-white">The ten risks</h2>
                <p className="text-xs text-gray-400">A risk is Covered only when every criterion behind it holds. The status is computed from the criteria above, never set by hand.</p>
              </div>
              <span className="text-xs text-gray-300" data-testid="posture-tally">{tallyLine(riskTally(cards))}</span>
            </div>
            <RiskGrid cards={cards} />
          </section>
          <p className="text-xs text-gray-500" data-testid="posture-disclaimer">{data.disclaimer}</p>
        </>
      ) : null}
      {attest ? <AttestDialog control={{ id: attest.id, title: attest.statement, requirement: attest.why }} busy={busy} onClose={onCloseAttest} onSubmit={onSubmitAttest} /> : null}
      {confirm ? <ConfirmDialog title={confirm.title} confirmLabel="Turn on" onConfirm={onConfirmEnable} onClose={onCloseEnable}
        body={<div className="space-y-2" data-testid="enable-confirm-body">{confirm.lines.map(l => <p key={l}>{l}</p>)}</div>} /> : null}
    </div>
  )
}

export default function AccountAgenticPosture() {
  const mode = adminModeOf(useStore(s => s.catalogContext))
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)
  const [attest, setAttest] = useState(null)

  const load = useCallback(() => {
    setErr('')
    return apiFetch('/api/posture/agentic', { keepSession: true })
      .then(async r => {
        const b = await r.json().catch(() => ({}))
        if (!r.ok) throw new Error(refusalLine(b, r.status))
        setData(b)
      }).catch(e => setErr(e.message || 'The request failed.'))
  }, [])
  useEffect(() => { load() }, [load])

  const submitAttest = async body => {
    setBusy(true)
    const s = data && data.scope ? { scope_kind: data.scope.kind, scope_id: data.scope.id } : {}
    const { status, data: out } = await send('POST', '/api/posture/agentic/attest', { ...s, ...body })
    setBusy(false)
    if (status === 201) {
      setAttest(null)
      setNotice({ tone: 'ok', text: 'Attestation recorded. It is in the audit log.' })
      load()
    } else setNotice({ tone: 'error', text: refusalLine(out, status) })
  }

  // "Turn on": the registry settings answer (locked, applies, editable) for the settings a criterion names. Only an admin may change
  // settings (the same check the Configuration page uses); a 403 from the route also means no button.
  const isAdmin = useIsAdmin()
  const [settings, setSettings] = useState(null)
  const [denied, setDenied] = useState(false)
  const [enabling, setEnabling] = useState(null)
  const loadSettings = useCallback(() => {
    if (!isAdmin) return Promise.resolve()
    return apiFetch('/api/settings/instance', { keepSession: true })
      .then(async r => {
        if (r.status === 401 || r.status === 403) { setDenied(true); return }
        const b = r.ok ? await r.json().catch(() => null) : null
        const by = {}
        for (const i of ((b && b.items) || [])) if (i && i.name) by[i.name] = i
        setSettings(by)
      }).catch(() => setSettings(null))
  }, [isAdmin])
  useEffect(() => { loadSettings() }, [loadSettings])

  const confirmEnable = async () => {
    const c = enabling
    const { status, data: out } = await send('PUT', `/api/settings/instance/${encodeURIComponent(c.enable.setting)}`, { value: c.enable.value })
    if (status >= 200 && status < 300) {
      setNotice({ tone: 'ok', text: enableDoneWords(c, settings && settings[c.enable.setting]) })
      load(); loadSettings()
    } else {
      if (status === 403 || status === 401) setDenied(true)
      setNotice({ tone: 'error', text: enableFailWords(status, out && out.reason) })
      loadSettings()
    }
  }

  return (
    <ScopeGate title="The agentic security posture is for administrators" body="Organization, department and workspace admins can see the posture check and attest the criteria that need a person. Ask one of them for access.">
      <AgenticPostureView data={data} err={err} notice={notice} busy={busy} mode={mode} attest={attest} onRetry={load} onAttest={setAttest}
        onCloseAttest={() => setAttest(null)} onSubmitAttest={submitAttest} onDismiss={() => setNotice(null)}
        settings={settings} canWrite={isAdmin && !denied} enabling={enabling} onEnable={c => { setNotice(null); setEnabling(c) }}
        onCloseEnable={() => setEnabling(null)} onConfirmEnable={confirmEnable} />
    </ScopeGate>
  )
}
