import { useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import useLoad from '../../components/ds/useLoad'
import Alert from '../../components/ds/Alert'
import EmptyState from '../../components/ds/EmptyState'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import { Pill } from '../../components/ds/Wf'
import { accountApi } from '../../workspaceApi'
import { adminModeOf } from '../../ds/adminLayout'
import { AccountGate, PageHeader } from './common'
import { SetupDrawer, DetailDrawer } from './IntegrationDrawers'
import { bodyFrom, countsLine, errorLines, fieldsFor, healthOf, stripLine, stripOf, tabsOf } from '../../ds/integrations'
import { cardFacts, offBanner, purposeGroups } from '../../ds/integrationsGallery'

// Admin > Integrations: one place to set up every sink and connector. Rust (cc-integrations) decides the presets, the groups, what
// leaves, the fields (fixed sets arrive as options and render as dropdowns), validation, health and the Test verdict; this page
// shows the gallery (grouped by purpose), opens a guided drawer, and calls /api/connectors. A secret is only ever a reference
// (env:NAME or file:/path), never a value.

async function send(method, path, body) {
  const r = await apiFetch(path, { method, headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
  const d = await r.json().catch(() => ({}))
  if (!r.ok) {
    const e = new Error(errorLines(d).join('; '))
    e.status = r.status
    e.code = d && d.error
    throw e
  }
  return d
}

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 border border-white/10'

function Card({ p, facts, count, onSetup }) {
  return (
    <li className="glass-card p-3 flex flex-col gap-2" data-testid={`preset-${p.id}`}>
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-sm font-bold text-white">{p.title}</h4>
        <Pill tone={p.tested === 'stub' ? 'ok' : 'plain'}>{p.tested === 'stub' ? 'Tested with a stand-in' : 'Not tried live'}</Pill>
      </div>
      <p className="text-xs text-gray-300">{p.sends}</p>
      <ul className="cc-text-label text-gray-400 space-y-0.5">
        {facts.reads ? <li><span className="font-bold text-gray-300">Reads: </span>{facts.reads}</li> : null}
        {facts.permission ? <li><span className="font-bold text-gray-300">Key needed: </span>{facts.permission}</li> : null}
        <li><span className="font-bold text-gray-300">{facts.reads ? 'Data: ' : 'Leaves: '}</span>{facts.leaves}</li>
        <li><span className="font-bold text-gray-300">If down: </span>{facts.fail}</li>
        <li><span className="font-bold text-gray-300">Secrets: </span>{facts.secrets.length ? `${facts.secrets.join(', ')} (env: or file: references only)` : 'none'}</li>
        <li><span className="font-bold text-gray-300">Egress: </span>{facts.egress}</li>
      </ul>
      <div className="mt-auto flex items-center justify-between gap-2 pt-1">
        <button type="button" onClick={() => onSetup(p)} aria-label={`Set up ${p.title}`}
          className="px-3 py-1.5 rounded bg-cyan-500/25 border border-cyan-500/40 text-cyan-100 text-xs hover:bg-cyan-500/35">Set up</button>
        {count ? <span className="cc-text-label text-gray-400">{count} connected</span> : null}
      </div>
    </li>
  )
}

function ComingCard({ c }) {
  return (
    <li className="glass-card p-3 flex flex-col gap-2 opacity-80" data-testid={`coming-${c.id}`}>
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-sm font-bold text-white">{c.title}</h4>
        <Pill tone="plain">Coming</Pill>
      </div>
      <p className="text-xs text-gray-400"><span className="font-bold text-gray-300">Not built yet: </span>{c.reason}</p>
    </li>
  )
}

function Row({ c, onOpen }) {
  const h = healthOf(c.health)
  return (
    <li className="glass-card p-3 flex items-center justify-between gap-3 flex-wrap" data-testid={`connector-${c.connector_id}`}>
      <div className="space-y-0.5 min-w-0">
        <h3 className="text-sm font-bold text-white flex items-center gap-2 flex-wrap">{c.name}
          <Pill tone={h.tone}>{h.text}</Pill>
          <Pill tone="plain">{c.scope_kind === 'org' ? 'Organization' : c.scope_kind === 'department' ? `Department ${c.scope_id}` : `Workspace ${c.workspace_id}`}</Pill>
        </h3>
        <p className="text-xs text-gray-400">{countsLine(c.health)}</p>
      </div>
      <button type="button" className={BTN} onClick={() => onOpen(c)} aria-label={`Open ${c.name}`}>Details</button>
    </li>
  )
}

export default function AccountIntegrations() {
  const mode = adminModeOf(useStore(s => s.catalogContext))
  const featuresPath = mode === 'plain' ? '/admin/features' : '/account/features'
  const extensionsPath = mode === 'plain' ? '/admin/extensions' : '/account/extensions'
  const [{ data: status }] = useLoad(() => send('GET', '/api/connectors/status').catch(() => null), [])
  const [{ loading, data, error }, reload] = useLoad(() => Promise.all([send('GET', '/api/connectors/schema'), send('GET', '/api/connectors')]), [])
  const [{ data: workspaces }] = useLoad(() => accountApi.workspaces().catch(() => []), [])
  const [query, setQuery] = useState('')
  const [setup, setSetup] = useState(null)
  const [open, setOpen] = useState(null)
  const [dead, setDead] = useState([])
  const [pullRuns, setPullRuns] = useState([])
  const [adding, setAdding] = useState(null)
  const [removing, setRemoving] = useState(null)
  const [note, setNote] = useState('')
  const [schema, list] = data || [null, null]
  const rows = (list && list.connectors) || []
  const off = (error && error.code === 'connectors_disabled') || (status && status.enabled === false)
  const banner = offBanner(status && status.enabled === false ? status : off ? { enabled: false, reason: '' } : null)
  const groups = purposeGroups(schema, query)
  const tabs = tabsOf(schema, rows)
  const customKinds = ((schema && schema.kinds) || []).filter(k => tabs.some(t => t.kinds.includes(k)))
  const shared = !!(schema && schema.shared)
  const openDetail = async (c) => {
    setOpen(c); setDead([]); setPullRuns([])
    if (String(c.kind).startsWith('usage_pull_')) {
      try { setPullRuns((await send('GET', `/api/connectors/${encodeURIComponent(c.connector_id)}/pull-runs`)).runs || []) } catch { /* the drawer shows none */ }
    }
    try { setDead((await send('GET', `/api/connectors/${encodeURIComponent(c.connector_id)}/dead-letters`)).dead_letters || []) } catch { /* the drawer shows none */ }
  }
  const refresh = async () => {
    reload()
    if (open) {
      try {
        const d = await send('GET', `/api/connectors/${encodeURIComponent(open.connector_id)}`)
        setOpen(d.connector)
        setDead((await send('GET', `/api/connectors/${encodeURIComponent(open.connector_id)}/dead-letters`)).dead_letters || [])
        if (String(open.kind).startsWith('usage_pull_')) setPullRuns((await send('GET', `/api/connectors/${encodeURIComponent(open.connector_id)}/pull-runs`)).runs || [])
      } catch { setOpen(null) }
    }
  }
  const countFor = (p) => rows.filter(r => r.kind === p.kind).length
  return (
    <AccountGate>
      <div className="space-y-4" data-testid="account-integrations">
        <PageHeader title="Integrations" />
        <p className="text-xs text-gray-300">Choose where telemetry, audit events and alerts go. Pick a destination, fill the few values it needs, test the connection, then save. Nothing is connected until you do, and secrets are references to an environment variable or a file, never the value. Every change is written to the audit log first.</p>
        {banner ? (
          <Alert tone="warn" title={banner.title} testid="integrations-off" action={<Link to={featuresPath} className="text-cyan-300 hover:text-cyan-200 underline text-xs">Open Features</Link>}>{banner.body}</Alert>
        ) : null}
        {error && !off ? <Alert>{error.message || 'The connectors could not be read.'}</Alert> : null}
        {loading && !data ? <p className="text-xs text-gray-400" role="status">Loading...</p> : null}
        {note ? <p className="text-xs text-cyan-200" role="status" data-testid="integrations-note">{note}</p> : null}
        {schema ? (
          <>
            {stripOf(rows) ? <p className="text-xs text-gray-300" role="status" data-testid="integrations-strip">Delivery: {stripLine(stripOf(rows))}</p> : null}
            <section aria-labelledby="mine-h" className="space-y-2">
              <h2 id="mine-h" className="text-sm font-bold text-white">Your connectors</h2>
              {rows.length === 0
                ? <EmptyState title="Nothing connected yet" body="Pick a destination below. You can test it before turning it on." testid="integrations-empty" />
                : <ul className="space-y-2">{rows.map(c => <Row key={c.connector_id} c={c} onOpen={openDetail} />)}</ul>}
            </section>
            <div>
              <input type="search" value={query} onChange={e => setQuery(e.target.value)} placeholder="Search Splunk, Datadog, Slack..." aria-label="Search destinations"
                className="w-full max-w-md px-3 py-1.5 rounded bg-white/5 border border-white/10 text-sm text-gray-100 placeholder:text-gray-500" />
            </div>
            {groups.length === 0 ? <p className="text-xs text-gray-400" role="status">No destination matches that search.</p> : null}
            {groups.map(g => (
              <section key={g.id} aria-labelledby={`g-${g.id}`} className="space-y-2" data-testid={`group-${g.id}`}>
                <div>
                  <h2 id={`g-${g.id}`} className="text-sm font-bold text-white">{g.label}</h2>
                  <p className="text-xs text-gray-400">{g.blurb}</p>
                </div>
                {g.presets.length === 0 && g.coming.length === 0
                  ? <p className="text-xs text-gray-400 rounded border border-dashed border-white/15 p-3" data-testid={`group-empty-${g.id}`}>{g.empty}</p>
                  : (
                    <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                      {g.presets.map(p => <Card key={p.id} p={p} facts={cardFacts(p, shared)} count={countFor(p)} onSetup={setSetup} />)}
                      {g.coming.map(c => <ComingCard key={c.id} c={c} />)}
                    </ul>
                  )}
              </section>
            ))}
            {customKinds.length > 0 ? (
              <section aria-labelledby="adv-h" className="space-y-2">
                <h2 id="adv-h" className="text-sm font-bold text-white">Advanced: configure a kind by hand</h2>
                <p className="text-xs text-gray-400">For a destination the gallery does not cover, or a workspace-level alert channel. These ask for every field.</p>
                <div className="flex flex-wrap gap-2">
                  {customKinds.map(k => (
                    <button key={k.id} type="button" onClick={() => setAdding(k)} title={k.description} className={BTN}>Add {k.title}</button>
                  ))}
                </div>
              </section>
            ) : null}
            <section aria-labelledby="byo-h" className="glass-card p-4 space-y-1" data-testid="build-your-own">
              <h2 id="byo-h" className="text-sm font-bold text-white">Build your own connector</h2>
              <p className="text-xs text-gray-300">Need a tool that is not listed? Write a small out-of-process connector or an extension that receives the same events and runs as its own process, outside the proxy. See the guides "Build a connector" and "Build an extension" in the documentation, then register it under <Link to={extensionsPath} className="text-cyan-300 hover:text-cyan-200 underline">Extensions</Link>.</p>
            </section>
          </>
        ) : null}
        {setup ? (
          <SetupDrawer preset={setup} facts={cardFacts(setup, shared)} send={send} onClose={() => setSetup(null)}
            onSaved={(m) => { setSetup(null); setNote(m); reload() }} />
        ) : null}
        {open ? <DetailDrawer c={open} deadLetters={dead} pullRuns={pullRuns} send={send} onClose={() => setOpen(null)} onChange={refresh} onRemove={(c) => setRemoving(c)} /> : null}
        {adding ? (
          <CreateDialog title={`Add ${adding.title}`} wide submitLabel="Add" fields={fieldsFor(adding, workspaces || [])} note="Added turned off. Test it, then turn it on."
            onSubmit={values => send('POST', '/api/connectors', bodyFrom(adding, values))}
            onClose={out => { setAdding(null); if (out) { setNote('Added. It is off until you turn it on.'); reload() } }} />
        ) : null}
        {removing ? (
          <ConfirmDialog title={`Remove ${removing.name}?`} body="Its dead-letter history is removed with it. Nothing already delivered is recalled." confirmLabel="Remove" danger
            onConfirm={() => send('DELETE', `/api/connectors/${encodeURIComponent(removing.connector_id)}`)}
            onClose={out => { setRemoving(null); if (out) { setOpen(null); reload() } }} />
        ) : null}
      </div>
    </AccountGate>
  )
}
