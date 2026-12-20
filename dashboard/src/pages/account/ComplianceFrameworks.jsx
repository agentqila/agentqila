import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import Alert from '../../components/ds/Alert'
import EmptyState from '../../components/ds/EmptyState'
import Modal from '../../components/ds/Modal'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import { PageHeader } from './common'
import useMyScopes from '../../components/ds/useMyScopes'
import { administersScope } from '../../ds/delegationsView'
import { adminModeOf } from '../../ds/adminLayout'
import { DISCLAIMER, countsLine, defaultExpiry, evidenceText, fixLink, refusalLine, ringGeometry, ringLabel, ringTone, sortControls, statusChip, whenText } from '../../ds/frameworksView'

// Admin console > Compliance frameworks (Security and compliance). Enable a framework for a scope, run a scan, read readiness per
// control, attest the controls that need a person, export. The Rust core (cc-compliance) decides every status and percentage; this
// page renders `GET /api/compliance/frameworks` and `/scan` and sends the admin's choice. Every change is audited first by the server.
// Readiness against the controls we can check; not a certification or legal advice; "not assessed" is never counted as compliant.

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

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-400'
const SELECT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200'
const TONE = { ok: 'text-emerald-300 border-emerald-500/40', warn: 'text-amber-300 border-amber-500/40', bad: 'text-red-300 border-red-500/40', info: 'text-sky-300 border-sky-500/40', off: 'text-gray-400 border-white/15' }
const RING = { ok: 'stroke-emerald-400', warn: 'stroke-amber-400', bad: 'stroke-red-400', off: 'stroke-gray-500' }

export function Chip({ tone, children, testid }) {
  return <span data-testid={testid} className={`inline-block px-2 py-0.5 rounded-full border cc-text-meta whitespace-nowrap ${TONE[tone] || TONE.off}`}>{children}</span>
}

/** The readiness ring: the percentage is also written as text in the middle, so colour is never the only signal. */
export function Ring({ name, pct, scanned }) {
  const g = ringGeometry(pct)
  return (
    <svg width="84" height="84" viewBox="0 0 84 84" role="img" aria-label={ringLabel(name, g.pct, scanned)} data-testid="readiness-ring">
      <circle cx="42" cy="42" r={g.r} fill="none" strokeWidth="8" className="stroke-white/10" />
      {scanned ? <circle cx="42" cy="42" r={g.r} fill="none" strokeWidth="8" strokeLinecap="round" className={RING[ringTone(g.pct, scanned)]}
        strokeDasharray={`${g.dash} ${g.c}`} transform="rotate(-90 42 42)" /> : null}
      <text x="42" y="47" textAnchor="middle" className="fill-white text-[15px] font-bold">{scanned ? `${g.pct}%` : '-'}</text>
    </svg>
  )
}

function FrameworkCard({ f, selected, busy, onSelect, onToggle, onScan }) {
  const coming = f.status !== 'available'
  const latest = f.latest
  return (
    <li className={`glass-card p-4 space-y-3 ${selected ? 'ring-1 ring-cyan-400/60' : ''}`} data-testid={`framework-${f.id}`}>
      <div className="flex items-start gap-3">
        <Ring name={f.name} pct={latest ? latest.readiness_pct : 0} scanned={!!latest} />
        <div className="min-w-0 space-y-1">
          <h3 className="text-sm font-bold text-white">{f.name}</h3>
          <p className="text-xs text-gray-400">{f.version}</p>
          {coming ? <Chip tone="off" testid="framework-coming">Coming</Chip>
            : <Chip tone={f.enabled ? 'ok' : 'off'} testid="framework-state">{f.enabled ? 'Enabled' : 'Not enabled'}</Chip>}
        </div>
      </div>
      <p className="text-xs text-gray-400">{f.summary}</p>
      {!coming ? <p className="text-xs text-gray-500">{f.controls} controls: {f.automatic} checked from this install, {f.manual} need a person.</p> : null}
      {latest ? <p className="text-xs text-gray-300" data-testid="framework-latest">{countsLine(latest.counts)}. Scanned {whenText(latest.scanned_at)}.</p> : null}
      {!coming ? (
        <div className="flex gap-2 flex-wrap">
          <button type="button" className={BTN} disabled={busy} onClick={() => onToggle(f)} data-testid="framework-toggle">{f.enabled ? 'Disable' : 'Enable'}</button>
          <button type="button" className={BTN} disabled={busy || !f.enabled} onClick={() => onScan(f)} data-testid="framework-scan">Scan now</button>
          <button type="button" className={BTN} disabled={!f.enabled} aria-pressed={selected} onClick={() => onSelect(f)} data-testid="framework-open">{selected ? 'Hide controls' : 'View controls'}</button>
        </div>
      ) : null}
    </li>
  )
}

function ControlTable({ scan, mode, onAttest }) {
  const rows = sortControls(scan.controls)
  return (
    <div className="overflow-x-auto" data-testid="control-table-wrap">
      <table className="w-full text-xs text-left" aria-label={`${scan.name} controls`} data-testid="control-table">
        <thead className="text-gray-400">
          <tr><th scope="col" className="py-2 pr-3">Status</th><th scope="col" className="pr-3">Reference</th><th scope="col" className="pr-3">Control</th><th scope="col" className="pr-3">Why</th><th scope="col" className="pr-3">Evidence</th><th scope="col">Action</th></tr>
        </thead>
        <tbody>
          {rows.map(c => {
            const st = statusChip(c.status)
            const link = c.status === 'compliant' || c.status === 'attested' || c.status === 'not_applicable' ? null : fixLink(c.fix, mode)
            return (
              <tr key={c.id} className="border-t border-white/5 align-top" data-testid={`control-${c.id}`}>
                <td className="py-2 pr-3"><Chip tone={st.tone} testid="control-status">{st.label}</Chip></td>
                <td className="pr-3 text-gray-300 whitespace-nowrap">{c.reference}</td>
                <td className="pr-3 max-w-xs"><span className="text-gray-100 font-medium">{c.title}</span><br /><span className="text-gray-400">{c.requirement}</span></td>
                <td className="pr-3 text-gray-300 max-w-xs">{c.why}{c.attestation ? <><br /><span className="text-gray-500">By {c.attestation.by}{c.attestation.note ? `: ${c.attestation.note}` : ''}</span></> : null}</td>
                <td className="pr-3 text-gray-400 font-mono">{evidenceText(c)}</td>
                <td className="space-y-1">
                  {c.check === 'manual' ? <button type="button" className={BTN} onClick={() => onAttest(c)} data-testid="control-attest">{c.status === 'attested' ? 'Attest again' : 'Attest'}</button> : null}
                  {link ? <Link to={link.to} className="block text-cyan-300 hover:text-cyan-200" data-testid="control-fix">Fix it: {link.label}</Link> : null}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export function AttestDialog({ control, busy, onClose, onSubmit }) {
  const [outcome, setOutcome] = useState('attested')
  const [note, setNote] = useState('')
  const [expires, setExpires] = useState(defaultExpiry())
  return (
    <Modal title={`Attest: ${control.title}`} onClose={onClose} testid="attest-dialog" description="You are recording that a person checked this control. We did not check it ourselves. Your name and the time are stored and written to the audit log.">
      <form className="space-y-3 px-5 py-4 text-xs text-gray-300" onSubmit={e => { e.preventDefault(); onSubmit({ control_id: control.id, outcome, note, expires_at: expires || null }) }}>
        <p className="text-gray-400">{control.requirement}</p>
        <label className="block" htmlFor="attest-outcome">Outcome</label>
        <select id="attest-outcome" className={SELECT} value={outcome} onChange={e => setOutcome(e.target.value)}>
          <option value="attested">This is in place</option>
          <option value="not_applicable">Not applicable to us</option>
        </select>
        <label className="block" htmlFor="attest-note">What did you check? (required, 500 characters at most)</label>
        <textarea id="attest-note" required maxLength={500} className="w-full h-24 bg-black/30 border border-white/10 rounded p-2 text-gray-200" value={note} onChange={e => setNote(e.target.value)} data-autofocus />
        <label className="block" htmlFor="attest-expiry">Valid until (the control needs attention again after this date)</label>
        <input id="attest-expiry" type="date" className={SELECT} value={expires} onChange={e => setExpires(e.target.value)} />
        <div className="flex justify-end gap-2 pt-2">
          <button type="button" className={BTN} onClick={onClose}>Cancel</button>
          <button type="submit" className={BTN} disabled={busy || !note.trim()} data-testid="attest-submit">Record attestation</button>
        </div>
      </form>
    </Modal>
  )
}

/** The page body from plain props (the tests render it for each state). */
export function ComplianceFrameworksView({ data, err, off, notice, busy, mode, scopeKey, openId, scan, scanErr, attest, orgAdmin = true, onScope, onRetry, onToggle, onScan, onSelect, onAttest, onCloseAttest, onSubmitAttest, onExport, onDismiss }) {
  return (
    <div className="space-y-4" data-testid="account-compliance-frameworks">
      <PageHeader title="Compliance frameworks" />
      <p className="text-xs text-gray-400" data-testid="compliance-disclaimer">{DISCLAIMER}</p>
      <p className="text-xs text-gray-500">
        {orgAdmin ? <><Link to="/account/features" className="text-cyan-300 hover:text-cyan-200">Features</Link> switches this on or off. Every enable, scan and attestation is written to the <Link to={mode === 'plain' ? '/admin/audit' : '/account/audit'} className="text-cyan-300 hover:text-cyan-200">audit log</Link>.</>
          : 'An organization admin switches this feature on or off. Every enable, scan and attestation is written to the audit log.'}
      </p>
      {notice ? <Alert tone={notice.tone} testid="compliance-notice" onDismiss={onDismiss}>{notice.text}</Alert> : null}
      {off ? <Alert tone="info" title="Compliance frameworks are switched off" testid="compliance-off">{orgAdmin ? <>Turn on Compliance frameworks under <Link to="/account/features" className="text-cyan-300">Features</Link> to enable a framework and run a scan.</> : 'Ask an organization admin to turn on Compliance frameworks under Features.'}</Alert> : null}
      {err && !off ? <Alert tone="error" title="Could not load the frameworks" testid="compliance-error" action={<button type="button" className={BTN} onClick={onRetry}>Retry</button>}>{err}</Alert> : null}
      {!data && !err && !off ? <div data-testid="compliance-loading" aria-busy="true"><LoadingSkeleton rows={4} /></div> : null}
      {data && data.scopes && data.scopes.length > 1 ? (
        <div className="flex items-center gap-2 text-xs text-gray-300">
          <label htmlFor="compliance-scope">Scope</label>
          <select id="compliance-scope" className={SELECT} value={scopeKey} onChange={e => onScope(e.target.value)} data-testid="compliance-scope">
            {data.scopes.map(s => <option key={`${s.kind}:${s.id}`} value={`${s.kind}:${s.id}`}>{s.label}</option>)}
          </select>
        </div>
      ) : data && data.scopes && data.scopes.length === 1 ? (
        <p className="text-xs text-gray-300" data-testid="compliance-scope-one">Scope: {data.scopes[0].label}</p>
      ) : null}
      {data && !data.frameworks.length ? <EmptyState title="No frameworks" body="No compliance frameworks are available in this build." testid="compliance-empty" /> : null}
      {data ? <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" aria-label="Frameworks">{data.frameworks.map(f => <FrameworkCard key={f.id} f={f} selected={openId === f.id} busy={busy} onSelect={onSelect} onToggle={onToggle} onScan={onScan} />)}</ul> : null}
      {openId && scanErr ? <Alert tone="error" testid="compliance-scan-error">{scanErr}</Alert> : null}
      {openId && !scan && !scanErr ? <div aria-busy="true" data-testid="compliance-scan-loading"><LoadingSkeleton rows={3} /></div> : null}
      {openId && scan && scan.latest ? (
        <section className="glass-card p-4 space-y-3" aria-label="Controls" data-testid="compliance-controls">
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <h2 className="text-sm font-bold text-white">{scan.latest.name}: {scan.latest.readiness_pct}% ready ({countsLine(scan.latest.counts)})</h2>
            <div className="flex gap-2 flex-wrap items-center">
              <span className="text-xs text-gray-400">Scanned {whenText(scan.latest.scanned_at)}</span>
              <button type="button" className={BTN} onClick={() => onExport('csv')} data-testid="export-csv">Export CSV</button>
              <button type="button" className={BTN} onClick={() => onExport('json')} data-testid="export-json">Export JSON</button>
              <button type="button" className={BTN} onClick={() => onExport('html')} data-testid="export-print">Printable report</button>
            </div>
          </div>
          <ControlTable scan={scan.latest} mode={mode} onAttest={onAttest} />
          {scan.history && scan.history.length > 1 ? <p className="text-xs text-gray-500">Earlier scans: {scan.history.slice(1, 6).map(h => `${h.readiness_pct}% (${whenText(h.scanned_at)})`).join('; ')}.</p> : null}
        </section>
      ) : null}
      {openId && scan && !scan.latest ? <EmptyState title="No scan yet" body="Run a scan to see readiness per control." testid="compliance-no-scan" /> : null}
      {attest ? <AttestDialog control={attest} busy={busy} onClose={onCloseAttest} onSubmit={onSubmitAttest} /> : null}
    </div>
  )
}

const parseScope = (key) => { const i = key.indexOf(':'); return i < 0 ? { kind: key, id: '' } : { kind: key.slice(0, i), id: key.slice(i + 1) } }
const qs = (s, extra = {}) => new URLSearchParams({ scope_kind: s.kind, scope_id: s.id, ...extra }).toString()

/** Reachable for organization admins and for department and workspace admins (the server's Rust scope rule decides which scopes each
 *  may act on, and the picker lists only those); anyone else is told why, and the server refuses them too. */
export function ScopeGate({ children, title = 'Compliance frameworks are for administrators', body = 'Organization, department and workspace admins can enable a framework, scan and attest at their own scope. Ask one of them for access.' }) {
  const user = useStore(s => s.user)
  const orgAdmin = user?.role === 'admin'
  const scopes = useMyScopes(!orgAdmin)
  if (orgAdmin || administersScope(scopes)) return children
  if (!scopes) return <div data-testid="compliance-gate-loading" aria-busy="true"><LoadingSkeleton rows={3} /></div>
  return <EmptyState testid="account-refused" title={title} body={body} />
}

export default function AccountComplianceFrameworks() {
  const mode = adminModeOf(useStore(s => s.catalogContext))
  const orgAdmin = useStore(s => s.user?.role) === 'admin'
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [off, setOff] = useState(false)
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)
  const [scopeKey, setScopeKey] = useState('')
  const [openId, setOpenId] = useState('')
  const [scan, setScan] = useState(null)
  const [scanErr, setScanErr] = useState('')
  const [attest, setAttest] = useState(null)

  const load = useCallback((key) => {
    const s = key ? parseScope(key) : null
    return apiFetch(`/api/compliance/frameworks${s ? `?${qs(s)}` : ''}`, { keepSession: true })
      .then(async r => {
        if (r.status === 404) { setOff(true); setData(null); setErr(''); return }
        if (!r.ok) { let b = {}; try { b = await r.json() } catch { b = {} } throw new Error(refusalLine(b, r.status)) }
        const b = await r.json()
        setOff(false); setData(b); setErr(''); setScopeKey(`${b.scope.kind}:${b.scope.id}`)
      }).catch(e => setErr(e.message || 'failed'))
  }, [])
  useEffect(() => { load('') }, [load])

  const loadScan = useCallback((fid, key) => {
    setScan(null); setScanErr('')
    const s = parseScope(key)
    return apiFetch(`/api/compliance/scan?${qs(s, { framework: fid })}`, { keepSession: true })
      .then(async r => { const b = await r.json().catch(() => ({})); if (!r.ok) throw new Error(refusalLine(b, r.status)); setScan(b) })
      .catch(e => setScanErr(e.message || 'failed'))
  }, [])

  const toggle = async f => {
    setBusy(true)
    const s = parseScope(scopeKey)
    const { status, data: out } = await send('POST', '/api/compliance/frameworks', { framework: f.id, scope_kind: s.kind, scope_id: s.id, enabled: !f.enabled })
    setBusy(false)
    setNotice(status === 200 ? { tone: 'ok', text: `${f.name} ${f.enabled ? 'disabled' : 'enabled'}. It is in the audit log.` } : { tone: 'error', text: refusalLine(out, status) })
    if (status === 200 && f.enabled && openId === f.id) { setOpenId(''); setScan(null) }
    load(scopeKey)
  }
  const runScan = async f => {
    setBusy(true)
    const s = parseScope(scopeKey)
    const { status, data: out } = await send('POST', '/api/compliance/scan', { framework: f.id, scope_kind: s.kind, scope_id: s.id })
    setBusy(false)
    setNotice(status === 200 ? { tone: 'ok', text: `${f.name}: ${out.readiness_pct}% ready. Not a certification.` } : { tone: 'error', text: refusalLine(out, status) })
    if (status === 200) { setOpenId(f.id); loadScan(f.id, scopeKey) }
    load(scopeKey)
  }
  const select = f => { if (openId === f.id) { setOpenId(''); setScan(null) } else { setOpenId(f.id); loadScan(f.id, scopeKey) } }
  const submitAttest = async body => {
    setBusy(true)
    const s = parseScope(scopeKey)
    const { status, data: out } = await send('POST', '/api/compliance/attest', { framework: openId, scope_kind: s.kind, scope_id: s.id, ...body })
    setBusy(false)
    if (status === 201) {
      setAttest(null)
      setNotice({ tone: 'ok', text: 'Attestation recorded. Run a scan to see it counted.' })
    } else setNotice({ tone: 'error', text: refusalLine(out, status) })
  }
  const exportAs = async fmt => {
    const s = parseScope(scopeKey)
    try {
      const r = await apiFetch(`/api/compliance/report?${qs(s, { framework: openId, format: fmt })}`, { keepSession: true })
      if (!r.ok) { let b = {}; try { b = await r.json() } catch { b = {} } setNotice({ tone: 'error', text: refusalLine(b, r.status) }); return }
      const blob = await r.blob()
      const url = URL.createObjectURL(blob)
      if (fmt === 'html') { window.open(url, '_blank', 'noopener') } else {
        const a = document.createElement('a'); a.href = url; a.download = `compliance-${openId}.${fmt}`; document.body.appendChild(a); a.click(); a.remove()
      }
      setTimeout(() => URL.revokeObjectURL(url), 60000)
    } catch { setNotice({ tone: 'error', text: 'The export failed.' }) }
  }
  const onScope = key => { setScopeKey(key); setOpenId(''); setScan(null); load(key) }
  return (
    <ScopeGate>
      <ComplianceFrameworksView orgAdmin={orgAdmin} data={data} err={err} off={off} notice={notice} busy={busy} mode={mode} scopeKey={scopeKey} openId={openId} scan={scan} scanErr={scanErr}
        attest={attest} onScope={onScope} onRetry={() => load(scopeKey)} onToggle={toggle} onScan={runScan} onSelect={select} onAttest={setAttest}
        onCloseAttest={() => setAttest(null)} onSubmitAttest={submitAttest} onExport={exportAs} onDismiss={() => setNotice(null)} />
    </ScopeGate>
  )
}
