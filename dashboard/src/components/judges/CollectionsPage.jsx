import React, { useState } from 'react'
import useLoad from '../ds/useLoad'
import useUnsavedChanges from '../ds/useUnsavedChanges'
import EmptyState from '../ds/EmptyState'
import { jget, jsend, useJudgeSchema, useTargetVersions } from './judgesApi'
import { BTN, BTN_MAIN, BTN_MONEY, ErrorList, Field, INPUT, ItemsEditor, LoadState, PageShell, Pill, Select, Td, Th } from './JudgesShared'
import {
  blankMember, canWrite, costNote, createCollectionBody, errorLines, isDirty, itemsBody, membersBody, membersToForm, modelCallGate, moveMember,
  optionsFrom, shortHash, slugOf, verdictLines,
} from './judgesLogic'

// Collections: a named, versioned set of members (pinned judges or free metrics), each with a pass bar and a weight. Rust expands
// them and decides the verdict of an apply; this page edits the member list and calls the API.

function MemberRow({ schema, m, i, last, onChange, onMove, onRemove, disabled, judges, get }) {
  const o = optionsFrom(schema)
  const versions = useTargetVersions('judge', m.kind === 'judge' ? m.id : '', get)
  const judgeRows = judges.filter((j) => j.status !== 'archived').map((j) => ({ value: j.judge_id, label: j.name }))
  const metricRows = o.freeMetrics
  const verRows = versions.map((v) => ({ value: String(v), label: `v${v}` }))
  return (
    <tr className="border-t border-cc-border" data-testid="member-row">
      <Td>{i + 1}</Td>
      <Td><Select id={`member-kind-${i}`} value={m.kind} rows={o.memberKinds} disabled={disabled} onChange={(v) => onChange({ ...m, kind: v, id: '', version: '' })} /></Td>
      <Td>{m.kind === 'judge'
        ? <Select id={`member-id-${i}`} value={m.id} rows={judgeRows} blank="choose a judge" disabled={disabled} onChange={(v) => onChange({ ...m, id: v, version: '' })} />
        : <Select id={`member-id-${i}`} value={m.id} rows={metricRows} blank="choose a metric" disabled={disabled} onChange={(v) => onChange({ ...m, id: v })} />}</Td>
      <Td>{m.kind === 'judge' ? <Select id={`member-version-${i}`} value={m.version} rows={verRows} blank="version" disabled={disabled} onChange={(v) => onChange({ ...m, version: v })} /> : <span className="text-gray-500">n/a</span>}</Td>
      <Td><input aria-label={`Pass bar of member ${i + 1}`} type="number" min="0" max="1" step="any" className={`${INPUT} w-20`} value={m.pass_bar} disabled={disabled} onChange={(e) => onChange({ ...m, pass_bar: e.target.value })} /></Td>
      <Td><input aria-label={`Weight of member ${i + 1}`} type="number" min="0" step="any" className={`${INPUT} w-16`} value={m.weight} disabled={disabled} onChange={(e) => onChange({ ...m, weight: e.target.value })} /></Td>
      <Td>{disabled ? null : (
        <span className="inline-flex gap-1">
          <button type="button" className={BTN} aria-label={`Move member ${i + 1} up`} disabled={i === 0} onClick={() => onMove(-1)}>Up</button>
          <button type="button" className={BTN} aria-label={`Move member ${i + 1} down`} disabled={last} onClick={() => onMove(1)}>Down</button>
          <button type="button" className={BTN} aria-label={`Remove member ${i + 1}`} onClick={onRemove}>Remove</button>
        </span>)}</Td>
    </tr>
  )
}

/** The ordered member list: kind (schema.member_kinds), a published judge version or a free metric (schema.free_metrics), pass bar, weight. */
export function MembersEditor({ schema, members, setMembers, disabled, judges, get = jget }) {
  return (
    <div className="space-y-2" data-testid="members-editor">
      <table className="w-full">
        <thead><tr><Th>#</Th><Th>Kind</Th><Th>Member</Th><Th>Version</Th><Th>Pass bar (0-1)</Th><Th>Weight</Th><Th><span className="sr-only">Actions</span></Th></tr></thead>
        <tbody>{members.map((m, i) => (
          <MemberRow key={i} schema={schema} m={m} i={i} last={i === members.length - 1} judges={judges} get={get} disabled={disabled}
            onChange={(nm) => setMembers(members.map((x, n) => (n === i ? nm : x)))} onMove={(d) => setMembers(moveMember(members, i, d))} onRemove={() => setMembers(members.filter((_, n) => n !== i))} />
        ))}</tbody>
      </table>
      {disabled ? null : <button type="button" className={BTN} onClick={() => setMembers([...members, blankMember(schema)])} data-testid="member-add">Add a member</button>}
    </div>
  )
}

function ApplyPanel({ schema, collectionId, versions, send }) {
  const published = versions.filter((v) => v && v.state === 'published')
  const [version, setVersion] = useState(published[0] ? String(published[0].version) : '')
  const [items, setItems] = useState([{ input: '', response: '', context: '' }])
  const [busy, setBusy] = useState(false)
  const [out, setOut] = useState(null)
  const [errs, setErrs] = useState([])
  const ready = itemsBody(items)
  const gate = modelCallGate({ schema, busy, items: ready.length })
  const run = async () => {
    setBusy(true); setErrs([]); setOut(null)
    const r = await send('POST', `/api/judge-collections/${encodeURIComponent(collectionId)}/apply`, { version: Number(version), items: ready })
    setBusy(false)
    if (r.ok) setOut(r.data); else setErrs(errorLines(r.data))
  }
  if (!published.length) return <p className="text-xs text-gray-500" data-testid="apply-none">Publish a version to apply it to items.</p>
  return (
    <div className="space-y-2" data-testid="collection-apply">
      <h4 className="text-xs font-semibold text-gray-200">Apply to items</h4>
      <Field label="Version" htmlFor="apply-version"><Select id="apply-version" value={version} rows={published.map((v) => ({ value: String(v.version), label: `v${v.version}` }))} onChange={setVersion} /></Field>
      <ItemsEditor items={items} onChange={setItems} disabled={!canWrite(schema)} />
      <p className="cc-text-meta text-amber-200" data-testid="apply-cost">{costNote(null, ready.length)} Free metrics are listed, not run here.</p>
      <button type="button" className={BTN_MONEY} disabled={!gate.ok || !version} title={gate.reason} onClick={run} data-testid="apply-run">Apply (calls the judge model)</button>
      {!gate.ok && gate.reason ? <p className="cc-text-meta text-gray-500">{gate.reason}</p> : null}
      <ErrorList lines={errs} />
      {out ? (
        <div data-testid="apply-verdict" className="glass-card p-3 space-y-1">
          {verdictLines(out.verdict).map((l, i) => <p key={i} className={`text-xs ${i === 0 ? (out.verdict.pass ? 'text-green-400' : 'text-red-300') : 'text-gray-300'}`}>{l}</p>)}
          {out.free_metrics && out.free_metrics.length ? <p className="cc-text-meta text-gray-500">Free metrics for the evaluation runner: {out.free_metrics.map((m) => (typeof m === 'string' ? m : m.id || m.name)).join(', ')}</p> : null}
          <p className="cc-text-meta text-gray-500 font-mono">eval run {out.eval_run}</p>
        </div>
      ) : null}
    </div>
  )
}

function VersionEditor({ schema, collection, latest, judges, onDone, send, get }) {
  const initial = membersToForm(latest.members)
  const [members, setMembers] = useState(initial)
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const write = canWrite(schema) && collection.status !== 'archived'
  const draft = latest.state === 'draft'
  const dirty = isDirty(initial, members)
  useUnsavedChanges(dirty)
  const base = `/api/judge-collections/${encodeURIComponent(collection.collection_id)}`
  const call = async (method, path, body) => {
    setBusy(true); setErrs([])
    const r = await send(method, path, body)
    setBusy(false)
    if (r.ok) { onDone(); return true }
    setErrs(errorLines(r.data)); return false
  }
  return (
    <div className="space-y-2" data-testid="collection-editor">
      <h4 className="text-xs font-semibold text-gray-200">{draft ? `Editing draft v${latest.version}` : `Version v${latest.version} (${latest.state}, read-only)`}</h4>
      <MembersEditor schema={schema} members={members} setMembers={setMembers} disabled={!(write && draft)} judges={judges} get={get} />
      <ErrorList lines={errs} />
      <div className="flex flex-wrap items-center gap-2">
        {write && draft ? <button type="button" className={BTN_MAIN} disabled={busy || !dirty} onClick={() => call('PATCH', `${base}/versions/${latest.version}`, { members: membersBody(members) })} data-testid="collection-save">Save draft</button> : null}
        {write && draft ? <button type="button" className={BTN_MAIN} disabled={busy || dirty} title={dirty ? 'Save the draft first' : 'Publishing freezes this version'} onClick={() => call('POST', `${base}/versions/${latest.version}/publish`, {})} data-testid="collection-publish">Publish</button> : null}
        {write && !draft ? <button type="button" className={BTN} disabled={busy} onClick={() => call('POST', `${base}/versions`, { from_version: latest.version })} data-testid="collection-new-draft">New draft from v{latest.version}</button> : null}
        {dirty ? <Pill tone="text-amber-300">unsaved changes</Pill> : null}
      </div>
    </div>
  )
}

/** GET /api/judge-collections/{id} as a drawer: versions, the rules using it, the member editor and Apply. */
export function CollectionDetail({ schema, data, judges, onChanged, onClose, send = jsend, get = jget }) {
  const { collection, versions, rules } = data
  const latest = (versions || [])[0]
  return (
    <aside className="glass-card p-4 space-y-4" data-testid="collection-drawer" aria-label={`Collection ${collection.name}`}>
      <div className="flex items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-gray-100">{collection.name}</h3>
          <p className="cc-text-meta text-gray-500 font-mono">{collection.slug} · {collection.scope_kind} · owner {collection.owner || 'none'} · {collection.status}</p>
          {collection.description ? <p className="text-xs text-gray-400 mt-1">{collection.description}</p> : null}
        </div>
        <button type="button" className={BTN} onClick={onClose}>Close</button>
      </div>
      <section data-testid="collection-used-by">
        <h4 className="text-xs font-semibold text-gray-200">Rules using it</h4>
        {rules && rules.length ? <ul className="text-xs text-gray-300 list-disc pl-4">{rules.map((r) => <li key={r.rule_id}>{r.name} ({r.enabled ? 'on' : 'off'})</li>)}</ul> : <p className="text-xs text-gray-500">No rule targets this collection.</p>}
      </section>
      <table className="w-full" data-testid="collection-versions">
        <thead><tr><Th>Version</Th><Th>State</Th><Th>Members</Th><Th>Hash</Th></tr></thead>
        <tbody>{(versions || []).map((v) => <tr key={v.version} className="border-t border-cc-border"><Td>v{v.version}</Td><Td>{v.state}</Td><Td>{(v.members || []).length}</Td><Td><code>{shortHash(v.body_hash) || 'not yet'}</code></Td></tr>)}</tbody>
      </table>
      {latest ? <VersionEditor key={`${collection.collection_id}-${latest.version}-${latest.state}`} schema={schema} collection={collection} latest={latest} judges={judges} onDone={onChanged} send={send} get={get} /> : null}
      <ApplyPanel key={`a-${collection.collection_id}-${(versions || []).length}-${latest ? latest.state : ''}`} schema={schema} collectionId={collection.collection_id} versions={versions || []} send={send} />
    </aside>
  )
}

export function CollectionCreate({ schema, judges, onCreated, onClose, send = jsend, get = jget }) {
  const o = optionsFrom(schema)
  const initial = { name: '', slug: '', description: '', scope_kind: (o.scopes.find((s) => s.value === 'workspace') || o.scopes[0] || { value: 'workspace' }).value, scope_id: '' }
  const [f, setF] = useState(initial)
  const [members, setMembers] = useState([blankMember(schema)])
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  useUnsavedChanges(isDirty(initial, f) || members.length !== 1 || isDirty(blankMember(schema), members[0]))
  const go = async () => {
    setBusy(true); setErrs([])
    const r = await send('POST', '/api/judge-collections', createCollectionBody(f, members))
    setBusy(false)
    if (r.ok) onCreated(r.data.collection && r.data.collection.collection_id); else setErrs(errorLines(r.data))
  }
  return (
    <aside className="glass-card p-4 space-y-3" data-testid="collection-create">
      <div className="flex items-center justify-between"><h3 className="text-sm font-semibold text-gray-100">New collection</h3><button type="button" className={BTN} onClick={onClose}>Cancel</button></div>
      <div className="flex flex-wrap gap-4">
        <Field label="Name" htmlFor="coll-name"><input id="coll-name" className={`${INPUT} w-56`} value={f.name} onChange={(e) => setF({ ...f, name: e.target.value, slug: f.slug === slugOf(f.name) ? slugOf(e.target.value) : f.slug })} /></Field>
        <Field label="Slug" htmlFor="coll-slug"><input id="coll-slug" className={`${INPUT} w-56`} value={f.slug} onChange={(e) => setF({ ...f, slug: e.target.value })} /></Field>
        <Field label="Scope" htmlFor="coll-scope" hint="Org and department scope need an org admin."><Select id="coll-scope" value={f.scope_kind} rows={o.scopes} onChange={(v) => setF({ ...f, scope_kind: v })} /></Field>
        {f.scope_kind === 'application' || f.scope_kind === 'agent' ? <Field label={`${f.scope_kind} id`} htmlFor="coll-scope-id"><input id="coll-scope-id" className={`${INPUT} w-48`} value={f.scope_id} onChange={(e) => setF({ ...f, scope_id: e.target.value })} /></Field> : null}
      </div>
      <Field label="Description" htmlFor="coll-desc"><input id="coll-desc" className={`${INPUT} w-full`} value={f.description} onChange={(e) => setF({ ...f, description: e.target.value })} /></Field>
      <MembersEditor schema={schema} members={members} setMembers={setMembers} judges={judges} get={get} />
      <ErrorList lines={errs} />
      <button type="button" className={BTN_MAIN} disabled={busy || !f.name.trim() || !f.slug.trim() || !members.length} onClick={go} data-testid="collection-create-go">Create collection (draft v1)</button>
    </aside>
  )
}

export function CollectionsView({ schema, collections, judges, selected, onSelect, onChanged, send = jsend, get = jget, drawer = null }) {
  const write = canWrite(schema)
  if (!collections.length && selected !== 'new') {
    return <EmptyState testid="collections-empty" title="No collections yet" body={write ? 'A collection groups judges and free metrics with a pass bar each, to apply to items or to run from a rule.' : 'Ask a workspace admin to create a collection.'}
      action={write ? { label: 'Create a collection', onClick: () => onSelect('new') } : null} />
  }
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,40rem)]">
      <div className="space-y-2">
        <div className="flex justify-end">{write ? <button type="button" className={BTN_MAIN} onClick={() => onSelect('new')} data-testid="collection-new">New collection</button> : null}</div>
        <table className="w-full" data-testid="collections-table">
          <thead><tr><Th>Name</Th><Th>Scope</Th><Th>Owner</Th><Th>Latest</Th><Th>Members</Th><Th>Status</Th><Th><span className="sr-only">Open</span></Th></tr></thead>
          <tbody>{collections.map((c) => (
            <tr key={c.collection_id} className="border-t border-cc-border" data-testid="collection-row">
              <Td className="text-gray-100">{c.name}</Td><Td>{c.scope_kind}</Td><Td>{c.owner || ''}</Td>
              <Td>{`v${c.latest_version}${c.latest ? ` ${c.latest.state}` : ''}`}</Td><Td>{c.latest ? (c.latest.members || []).length : ''}</Td><Td>{c.status}</Td>
              <Td><button type="button" className={BTN} onClick={() => onSelect(c.collection_id)}>Open</button></Td>
            </tr>))}</tbody>
        </table>
      </div>
      <div>{selected === 'new' ? <CollectionCreate schema={schema} judges={judges} send={send} get={get} onClose={() => onSelect('')} onCreated={(id) => { onChanged(); onSelect(id || '') }} /> : drawer}</div>
    </div>
  )
}

function Drawer({ schema, id, judges, onChanged, onClose }) {
  const [q, reload] = useLoad(() => jget(`/api/judge-collections/${encodeURIComponent(id)}`), [id])
  return (
    <LoadState q={q} onRetry={reload} rows={5}>
      {q.data ? <CollectionDetail schema={schema} data={q.data} judges={judges} onClose={onClose} onChanged={() => { reload(); onChanged() }} /> : null}
    </LoadState>
  )
}

export default function CollectionsPage() {
  const [sq, reloadSchema] = useJudgeSchema()
  const [cq, reloadColl] = useLoad(() => jget('/api/judge-collections'), [])
  const [jq, reloadJudges] = useLoad(() => jget('/api/judges'), [])
  const [selected, setSelected] = useState('')
  const q = { loading: sq.loading || cq.loading || jq.loading, error: sq.error || cq.error || jq.error }
  const retry = () => { reloadSchema(); reloadColl(); reloadJudges() }
  const judges = (jq.data && jq.data.judges) || []
  return (
    <PageShell title="Collections" intro="Named sets of judges and free metrics with a pass bar each: apply one to items, or point a rule at it." schema={sq.data} testid="collections-page">
      <LoadState q={q} onRetry={retry}>
        {sq.data && cq.data && jq.data ? (
          <CollectionsView schema={sq.data} collections={cq.data.collections || []} judges={judges} selected={selected} onSelect={setSelected} onChanged={reloadColl}
            drawer={selected && selected !== 'new' ? <Drawer key={selected} schema={sq.data} id={selected} judges={judges} onChanged={reloadColl} onClose={() => setSelected('')} /> : null} />
        ) : null}
      </LoadState>
    </PageShell>
  )
}
