import React, { useEffect, useRef, useState } from 'react'
import InfoTip from './InfoTip'
import ConfirmDialog from './ConfirmDialog'
import { revisionGate } from '../../ds/requestRevision'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import { useStore } from '../../store'
import { NO_MATCH, EXAMPLES, matchView, issueSentence, backupLabel } from '../../ds/clientsEditor'
import { sendError, PROVIDER_RESTART } from '../../ds/upstreamsEditor'
import { HOW_TO } from '../../ds/routing'

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const INPUT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let out = null
  try { out = await r.json() } catch { out = null }
  return { status: r.status, ok: r.ok, body: out || {} }
}

function Copy({ text }) {
  const [done, setDone] = useState(false)
  const copy = () => {
    try { navigator.clipboard.writeText(text).then(() => setDone(true), () => setDone(false)) } catch { setDone(false) }
  }
  return (
    <span className="inline-flex items-baseline gap-2">
      <code className="text-xs font-mono text-gray-200">{text}</code>
      <button type="button" onClick={copy} className="text-xs font-mono text-cyan-300 hover:underline" aria-label={`Copy ${text}`}>{done ? 'Copied' : 'Copy'}</button>
    </span>
  )
}

/* "Which client would this request use?": the same matcher the proxy uses, over the table in force. */
function Tester({ routes, initialMatch }) {
  const [probe, setProbe] = useState({ route: EXAMPLES[0].route, user_agent: EXAMPLES[0].user_agent })
  const [match, setMatch] = useState(initialMatch || null)
  const [err, setErr] = useState('')
  const gate = useRef(revisionGate())
  const run = (p) => {
    const revision = gate.current.next()
    setErr(''); setMatch(null)
    send('POST', '/api/connect/clients/match', p).then(r => { if (gate.current.current(revision)) { if (r.ok) setMatch(r.body); else setErr(r.body.error || 'refused') } },
      () => { if (gate.current.current(revision)) setErr('The dashboard did not answer') })
  }
  const mv = matchView(match)
  return (
    <section className="space-y-2" aria-labelledby="clients-test-h" data-testid="clients-test">
      <h4 id="clients-test-h" className="text-sm text-gray-200 flex items-center gap-2">Which client would this request use? <InfoTip label="About the request tester">Asks the same matcher the proxy uses, over the settings in force. Nothing is sent anywhere.</InfoTip></h4>
      <div className="flex flex-wrap gap-2 items-end">
        <label className="text-xs text-gray-300" htmlFor="clients-test-route">Route</label>
        <input id="clients-test-route" className={INPUT} value={probe.route} list="clients-test-route-suggest" onChange={(e) => setProbe({ ...probe, route: e.target.value })} />
        <datalist id="clients-test-route-suggest">{(routes || []).map((x) => <option key={x} value={x} />)}</datalist>
        <label className="text-xs text-gray-300" htmlFor="clients-test-ua">User-Agent</label>
        <input id="clients-test-ua" className={INPUT} value={probe.user_agent} list="clients-test-ua-suggest" onChange={(e) => setProbe({ ...probe, user_agent: e.target.value })} />
        <datalist id="clients-test-ua-suggest">{EXAMPLES.map((x) => <option key={x.label} value={x.user_agent} />)}</datalist>
        <button type="button" className={BTN} onClick={() => run(probe)} data-testid="clients-test-run">Test</button>
      </div>
      <div className="flex flex-wrap gap-2">
        {EXAMPLES.map((x) => <button key={x.label} type="button" className={BTN} onClick={() => { setProbe({ route: x.route, user_agent: x.user_agent }); run({ route: x.route, user_agent: x.user_agent }) }}>{x.label}</button>)}
      </div>
      <div role="status" aria-live="polite" data-testid="clients-test-result">
        {err ? <p className="text-xs text-amber-300">The test could not run ({err}).</p>
          : mv ? (
            <div className="space-y-1">
              <p className="text-xs text-gray-200">Profile: <span className="font-mono">{mv.id}</span>. Why: {mv.why}</p>
              {mv.rows.length ? <table className="text-xs text-gray-300"><tbody>{mv.rows.map(([k, v]) => <tr key={k}><th scope="row" className="text-left text-gray-500 font-normal pr-3">{k}</th><td className="font-mono">{v}</td></tr>)}</tbody></table> : null}
            </div>)
            : <p className="text-xs text-gray-400">{NO_MATCH}.</p>}
      </div>
    </section>
  )
}

/* One list of saved versions with Revert. `kind`: clients | upstreams. */
function Versions({ kind, title, versions, block, cfgVersion, onReverted, setConfirm }) {
  const restart = kind === 'upstreams' ? ` ${PROVIDER_RESTART}` : ''
  return (
    <div className="space-y-1" data-testid={`${kind}-versions`}>
      <h5 className="text-xs text-gray-300">{title}</h5>
      {versions.length ? (
        <ul className="space-y-0.5">{versions.map((v) => (
          <li key={v.name} className="text-xs text-gray-300 flex items-center gap-2">
            <span className="font-mono">{backupLabel(v)}</span>
            <button type="button" className={BTN} disabled={!!block} title={block || undefined}
              onClick={() => setConfirm({ title: 'Revert to this version?', body: `The file saved before ${backupLabel(v)} comes back (after the validator accepts it); the current file is kept as a backup.${restart}`, label: 'Revert',
                run: async () => {
                  const r = await send('POST', `/api/connect/${kind}/revert`, { name: v.name, expected_version: cfgVersion || null })
                  if (!r.ok) throw new Error(kind === 'clients' ? (r.status === 422 ? (r.body.issues || []).map(issueSentence).join(' ') : (r.body.error || `HTTP ${r.status}`)) : sendError(r.status, r.body, []))
                  onReverted(kind)
                  return r.body
                } })}>Revert</button>
          </li>))}
        </ul>
      ) : <p className="text-xs text-gray-400">No previous versions yet. <InfoTip label="About version history">Each save keeps the file it replaces (the last 10).</InfoTip></p>}
    </div>
  )
}

/* The page's rare tools, behind the Tools disclosure: the request tester, the version history (clients and providers)
   with Revert, and how the settings are stored. `clientsCfg` / `upstreamsCfg`: the editors' loaded configs (version, env
   file in use, route options). `editing`: an edit view is open (Revert waits). `rev` reloads the lists; `onReverted()`.
   `initial` (tests): {clientVersions, upstreamVersions, match}. */
export default function RoutingTools({ initial = null, clientsCfg = null, upstreamsCfg = null, editing = false, rev = 0, onReverted = null }) {
  const role = useStore((s) => (s.user ? s.user.role : null))
  const perms = useStore((s) => s.permissions)
  const canConfig = Array.isArray(perms) ? perms.includes('config') : role === 'admin'
  const [cv, setCv] = useState(initial ? initial.clientVersions || [] : [])
  const [uv, setUv] = useState(initial ? initial.upstreamVersions || [] : [])
  const [confirm, setConfirm] = useState(null)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    if (initial) return
    fetchJson('/api/connect/clients/versions').then((x) => setCv(x.versions || []), () => setCv([]))
    if (canConfig) fetchJson('/api/connect/upstreams/versions').then((x) => setUv(x.versions || []), () => setUv([]))
  }, [initial, rev, canConfig])  // eslint-disable-line react-hooks/exhaustive-deps
  const base = !canConfig ? 'Needs the config privilege (admin role)' : editing ? 'Save or cancel the open edit first' : ''
  const cBlock = base || (clientsCfg && clientsCfg.env_file_in_use ? 'CC_CLIENTS_FILE is set: edit that file' : '')
  const uBlock = base || (upstreamsCfg && upstreamsCfg.env_file_in_use ? 'CC_UPSTREAMS_FILE is set: edit that file' : '')
  const reverted = (kind) => {
    setNotice(kind === 'clients' ? 'Reverted; the proxy reloads within about a second.' : `Reverted. ${PROVIDER_RESTART}`)
    if (onReverted) onReverted(kind)
  }
  const routes = ((clientsCfg && clientsCfg.options) || {}).routes || []
  return (
    <div className="space-y-4" data-testid="routing-tools-body">
      <Tester routes={routes} initialMatch={initial ? initial.match : null} />
      <section className="space-y-2" aria-labelledby="routing-versions-h" data-testid="routing-versions">
        <h4 id="routing-versions-h" className="text-sm text-gray-200">Version history</h4>
        <Versions kind="clients" title="Clients" versions={cv} block={cBlock} cfgVersion={clientsCfg && clientsCfg.version} onReverted={reverted} setConfirm={setConfirm} />
        {canConfig ? <Versions kind="upstreams" title="Providers" versions={uv} block={uBlock} cfgVersion={upstreamsCfg && upstreamsCfg.version} onReverted={reverted} setConfirm={setConfirm} /> : null}
        {notice ? <p className="text-xs text-gray-200" role="status" data-testid="routing-versions-notice">{notice}</p> : null}
      </section>
      <section className="space-y-1" data-testid="routing-howto">
        <h4 className="text-sm text-gray-200 flex items-center gap-2">How the settings are stored <InfoTip label="About how the settings are stored">This page edits managed files in the dashboard's state folder; provider changes apply at the proxy's next restart.</InfoTip></h4>
        <p className="text-xs text-gray-400">The files the proxy reads:</p>
        <ul className="text-xs text-gray-400">{HOW_TO.files.map((f) => <li key={f.name}><code className="font-mono text-gray-200">{f.name}</code>: {f.what}</li>)}</ul>
        <ul className="space-y-0.5">{HOW_TO.commands.map((c) => <li key={c}><Copy text={c} /></li>)}</ul>
        <p className="text-xs text-gray-400">{HOW_TO.reload}</p>
        <p className="text-xs text-gray-400">Docs: {HOW_TO.docs.map((p) => <code key={p} className="font-mono text-gray-200 mr-2">{p}</code>)}</p>
      </section>
      {confirm ? (
        <ConfirmDialog title={confirm.title} body={confirm.body} confirmLabel={confirm.label} danger={!!confirm.danger}
          onConfirm={confirm.run} onClose={() => setConfirm(null)} />
      ) : null}
    </div>
  )
}
