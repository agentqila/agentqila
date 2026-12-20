import React, { useEffect, useState } from 'react'
import useLoad from '../ds/useLoad'
import useUnsavedChanges from '../ds/useUnsavedChanges'
import EmptyState from '../ds/EmptyState'
import { jget, jsend, useJudgeSchema } from './judgesApi'
import JudgeConfigFields from './JudgeConfigFields'
import JudgePolicyPanel from './JudgePolicyPanel'
import { JudgeDryRun, JudgeForecast, JudgeGovernance, JudgeReport, JudgeTestSets } from './JudgeTools'
import { isFreeKind } from './judgesConfigLogic'
import {
  BTN, BTN_MAIN, BTN_MONEY, ChipInput, CheckGroup, ErrorList, Field, INPUT, ItemsEditor, LoadState, PageShell, Pill, Select, Td, Th,
} from './JudgesShared'
import {
  fullBody, blankJudge, canWrite, costNote, createJudgeBody, defaultCap, errorLines, formFromBody, isDirty, isPublished, itemsBody, judgeRow, limitsOf,
  modelCallGate, optionsFrom, shortHash, slugOf, versionActions, fmtUsd, SETTINGS_HREF,
} from './judgesLogic'

// Judges: named, versioned judge definitions. Rust validates and hashes every version; this page lists, edits and calls the API.

/** The Anthropic models with a known price (Settings > Evaluation); an empty list falls back to a text box. */
function useKnownModels() {
  const [list, setList] = useState([])
  useEffect(() => {
    let live = true
    jget('/api/settings/evaluation').then((d) => { if (live && d && Array.isArray(d.anthropic_models)) setList(d.anthropic_models) }).catch(() => {})
    return () => { live = false }
  }, [])
  return list
}

/** The editable fields of one judge version, all fixed sets from the schema. */
export function JudgeFields({ schema, form, setForm, disabled, models = [] }) {
  const o = optionsFrom(schema)
  const lim = limitsOf(schema)
  const set = (k) => (v) => setForm({ ...form, [k]: v })
  const free = isFreeKind(form.cfg && form.cfg.kind)
  return (
    <div className="space-y-3" data-testid="judge-fields">
      {form.cfg ? <JudgeConfigFields schema={schema} cfg={form.cfg} setCfg={(cfg) => setForm({ ...form, cfg })} disabled={disabled} /> : null}
      {free ? null : <>
      <Field label="Criteria" htmlFor="judge-prompt" hint={`Use ${((schema && schema.placeholders) || []).filter((p) => p !== 'expected').map((p) => `{{${p}}}`).join(', ')}. At most ${lim.max_prompt_chars || 8000} characters. This is configuration, stored for everyone who can see the judge: do not paste customer data.`}>
        <textarea id="judge-prompt" className={`${INPUT} w-full`} rows={6} value={form.prompt} disabled={disabled} onChange={(e) => set('prompt')(e.target.value)} />
      </Field>
      <CheckGroup id="judge-evidence" legend="Evidence the judge reads" rows={o.evidence} value={form.evidence} onChange={set('evidence')} disabled={disabled} />
      <JudgeModelRole provider={form.provider} model={form.model} />
      <div className="flex flex-wrap gap-4">
        <Field label="Scale" htmlFor="judge-scale"><Select id="judge-scale" value={form.scale} rows={o.scales} onChange={set('scale')} disabled={disabled} /></Field>
      </div>
      <ChipInput id="judge-labels" label={`Labels (optional, at most ${lim.max_labels || 8})`} value={form.labels} onChange={set('labels')} disabled={disabled} placeholder="a label, press Enter" />
      </>}
      {free && form.cfg.kind === 'webhook' ? <CheckGroup id="judge-evidence" legend="Evidence sent to the webhook" rows={o.evidence} value={form.evidence} onChange={set('evidence')} disabled={disabled} /> : null}
    </div>
  )
}

/** Test on supplied items. The estimate is a read; only the button calls the judge model. */
export function JudgeTestPanel({ schema, judgeId, version, send = jsend }) {
  const [items, setItems] = useState([{ input: '', response: '', context: '' }])
  const [perCall, setPerCall] = useState(null)
  const [busy, setBusy] = useState(false)
  const [out, setOut] = useState(null)
  const [errs, setErrs] = useState([])
  useEffect(() => {
    let live = true
    send('POST', '/api/judge-rules/preview', { target_kind: 'judge', target_id: judgeId, target_version: version, sample_pct: 100, daily_cap_usd: defaultCap(schema) || 1 })
      .then((r) => { if (live) setPerCall(r.ok && r.data.known_price ? r.data.est_cost_per_call_usd : null) })
    return () => { live = false }
  }, [judgeId, version]) // eslint-disable-line react-hooks/exhaustive-deps -- the estimate belongs to the version, not to the typed items
  const ready = itemsBody(items)
  const gate = modelCallGate({ schema, busy, items: ready.length })
  const run = async () => {
    setBusy(true); setErrs([]); setOut(null)
    const r = await send('POST', `/api/judges/${encodeURIComponent(judgeId)}/versions/${version}/test`, { items: ready })
    setBusy(false)
    if (r.ok) setOut(r.data); else setErrs(errorLines(r.data))
  }
  return (
    <div className="space-y-2" data-testid="judge-test">
      <h4 className="text-xs font-semibold text-gray-200">Test on items</h4>
      <ItemsEditor items={items} onChange={setItems} disabled={!canWrite(schema)} />
      <p className="cc-text-meta text-amber-200" data-testid="judge-test-cost">{costNote(perCall, ready.length)}</p>
      <button type="button" className={BTN_MONEY} disabled={!gate.ok} title={gate.reason} onClick={run} data-testid="judge-test-run">Run the test (calls the judge model)</button>
      {!gate.ok && gate.reason ? <p className="cc-text-meta text-gray-500">{gate.reason}</p> : null}
      <ErrorList lines={errs} />
      {out ? (
        <div data-testid="judge-test-result">
          <p className="text-xs text-gray-300">Cost of this test: {fmtUsd(out.cost_usd)}</p>
          <table className="w-full"><thead><tr><Th>Item</Th><Th>State</Th><Th>Code</Th><Th>Score</Th><Th>Cost</Th></tr></thead>
            <tbody>{(out.results || []).map((r, i) => (
              <tr key={i} className="border-t border-cc-border"><Td>{i + 1}</Td><Td>{r.state}</Td><Td>{r.code || ''}</Td><Td>{r.value == null ? 'no score' : Number(r.value).toFixed(2)}</Td><Td>{fmtUsd(r.cost)}</Td></tr>
            ))}</tbody></table>
        </div>
      ) : null}
    </div>
  )
}

function VersionHistory({ versions, latestNo }) {
  return (
    <table className="w-full" data-testid="judge-versions">
      <thead><tr><Th>Version</Th><Th>State</Th><Th>Hash</Th><Th>Published</Th></tr></thead>
      <tbody>{versions.map((v) => (
        <tr key={v.version} className="border-t border-cc-border"><Td>v{v.version}{v.version === latestNo ? ' (latest)' : ''}</Td><Td>{v.state}</Td><Td title={v.body_hash}><code>{shortHash(v.body_hash) || 'not yet'}</code></Td><Td>{v.published_at ? String(v.published_at).slice(0, 10) : ''}</Td></tr>
      ))}</tbody>
    </table>
  )
}

/** The latest version of a judge as an editable form (a draft) or a read-only one. */
function VersionEditor({ schema, judge, latest, onDone, send }) {
  const initial = formFromBody(latest.body, schema)
  const [form, setForm] = useState(initial)
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const models = useKnownModels()
  const acts = versionActions(judge, latest, schema)
  const dirty = isDirty(initial, form)
  useUnsavedChanges(dirty)
  const call = async (method, path, body) => {
    setBusy(true); setErrs([])
    const r = await send(method, path, body)
    setBusy(false)
    if (!r.ok) { setErrs(errorLines(r.data)); return false }
    return true
  }
  const base = `/api/judges/${encodeURIComponent(judge.judge_id)}`
  const save = async () => { if (await call('PATCH', `${base}/versions/${latest.version}`, { body: fullBody(form) })) onDone() }
  const publish = async () => { if (await call('POST', `${base}/versions/${latest.version}/publish`, {})) onDone() }
  const newDraft = async () => { if (await call('POST', `${base}/versions`, { from_version: latest.version })) onDone() }
  return (
    <div className="space-y-3" data-testid="judge-editor">
      <h4 className="text-xs font-semibold text-gray-200">{acts.edit ? `Editing draft v${latest.version}` : `Version v${latest.version} (${latest.state}, read-only)`}</h4>
      <JudgeFields schema={schema} form={form} setForm={setForm} disabled={!acts.edit} models={models} />
      <ErrorList lines={errs} />
      <div className="flex flex-wrap items-center gap-2">
        {acts.edit ? <button type="button" className={BTN_MAIN} disabled={busy || !dirty} onClick={save} data-testid="judge-save">Save draft</button> : null}
        {acts.publish ? <button type="button" className={BTN_MAIN} disabled={busy || dirty} title={dirty ? 'Save the draft first' : 'Publishing freezes this version'} onClick={publish} data-testid="judge-publish">Publish</button> : null}
        {acts.newDraft ? <button type="button" className={BTN} disabled={busy} onClick={newDraft} data-testid="judge-new-draft">New draft from v{latest.version}</button> : null}
        {dirty ? <Pill tone="text-amber-300">unsaved changes</Pill> : null}
      </div>
    </div>
  )
}

function ForkForm({ schema, judge, onDone, send }) {
  const o = optionsFrom(schema)
  const [f, setF] = useState({ name: `${judge.name} (copy)`, slug: slugOf(`${judge.slug}-copy`), scope_kind: (o.scopes.find((s) => s.value === 'workspace') || o.scopes[0] || { value: 'workspace' }).value, scope_id: '' })
  const [errs, setErrs] = useState([])
  const go = async () => {
    const body = { name: f.name.trim(), slug: f.slug.trim(), scope_kind: f.scope_kind }
    if ((f.scope_kind === 'application' || f.scope_kind === 'agent') && f.scope_id.trim()) body.scope_id = f.scope_id.trim()
    const r = await send('POST', `/api/judges/${encodeURIComponent(judge.judge_id)}/fork`, body)
    if (r.ok) onDone(r.data.judge && r.data.judge.judge_id); else setErrs(errorLines(r.data))
  }
  return (
    <div className="space-y-2 glass-card p-3" data-testid="judge-fork-form">
      <Field label="Name" htmlFor="fork-name"><input id="fork-name" className={`${INPUT} w-64`} value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} /></Field>
      <Field label="Slug" htmlFor="fork-slug"><input id="fork-slug" className={`${INPUT} w-64`} value={f.slug} onChange={(e) => setF({ ...f, slug: e.target.value })} /></Field>
      <Field label="Scope" htmlFor="fork-scope"><Select id="fork-scope" value={f.scope_kind} rows={o.scopes} onChange={(v) => setF({ ...f, scope_kind: v })} /></Field>
      {f.scope_kind === 'application' || f.scope_kind === 'agent' ? <Field label={`${f.scope_kind} id`} htmlFor="fork-scope-id"><input id="fork-scope-id" className={`${INPUT} w-64`} value={f.scope_id} onChange={(e) => setF({ ...f, scope_id: e.target.value })} /></Field> : null}
      <ErrorList lines={errs} />
      <button type="button" className={BTN_MAIN} disabled={!f.name.trim() || !f.slug.trim()} onClick={go} data-testid="judge-fork-go">Create the fork</button>
    </div>
  )
}

/** The drawer of one judge: details, version history, used by, the editor and the test panel. `data` is GET /api/judges/{id}. */
export function JudgeDetail({ schema, data, onChanged, onClose, send = jsend, you = {} }) {
  const { judge, versions, used_by: usedBy, latest } = data
  const [errs, setErrs] = useState([])
  const [forking, setForking] = useState(false)
  const acts = versionActions(judge, latest, schema)
  const archive = async () => {
    const r = await send('PATCH', `/api/judges/${encodeURIComponent(judge.judge_id)}`, { rev: judge.rev, status: 'archived' })
    if (r.ok) onChanged(); else setErrs(errorLines(r.data))
  }
  return (
    <aside className="glass-card p-4 space-y-4" data-testid="judge-drawer" aria-label={`Judge ${judge.name}`}>
      <div className="flex items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-gray-100">{judge.name}</h3>
          <p className="cc-text-meta text-gray-500 font-mono">{judge.slug} · {judgeRow(judge).scope} · owner {judge.owner || 'none'} · {judge.status}</p>
          {judge.description ? <p className="text-xs text-gray-400 mt-1">{judge.description}</p> : null}
        </div>
        <button type="button" className={BTN} onClick={onClose}>Close</button>
      </div>
      {judge.scope_kind === 'system' ? <p className="text-xs text-gray-400" data-testid="judge-builtin-note">Built-in judge: read-only. Fork it to change the criteria.</p> : null}
      <div className="flex flex-wrap gap-2">
        {acts.fork ? <button type="button" className={BTN_MAIN} onClick={() => setForking(true)} data-testid="judge-fork">Fork</button> : null}
        {acts.archive ? <button type="button" className={BTN} onClick={archive} data-testid="judge-archive">Archive</button> : null}
      </div>
      {forking ? <ForkForm schema={schema} judge={judge} send={send} onDone={() => { setForking(false); onChanged() }} /> : null}
      <ErrorList lines={errs} testid="judge-archive-errors" />
      <section data-testid="judge-used-by">
        <h4 className="text-xs font-semibold text-gray-200">Used by</h4>
        {usedBy && usedBy.length ? <ul className="text-xs text-gray-300 list-disc pl-4">{usedBy.map((r) => <li key={r.rule_id}>{r.name}</li>)}</ul> : <p className="text-xs text-gray-500">No enabled rule uses this judge.</p>}
      </section>
      <VersionHistory versions={versions || []} latestNo={judge.latest_version} />
      {latest ? <VersionEditor key={`${judge.judge_id}-${latest.version}-${latest.state}-${latest.body_hash || ''}`} schema={schema} judge={judge} latest={latest} onDone={onChanged} send={send} /> : null}
      {latest ? <JudgeGovernance judge={judge} versions={versions || []} you={you} onChanged={onChanged} send={send} /> : null}
      {latest ? <JudgeDryRun key={`d-${judge.judge_id}-${latest.version}`} judge={judge} version={latest.version} kind={(latest.body.config || {}).kind || 'llm'} send={send} /> : null}
      {latest ? <JudgeForecast key={`f-${judge.judge_id}-${latest.version}`} judge={judge} version={latest.version} /> : null}
      {latest ? <JudgeTestPanel key={`t-${judge.judge_id}-${latest.version}`} schema={schema} judgeId={judge.judge_id} version={latest.version} send={send} /> : null}
      {latest ? <JudgeTestSets key={`s-${judge.judge_id}-${latest.version}`} judge={judge} version={latest.version} schema={schema} canWrite={canWrite(schema)} canAuthor={you.canAuthor} send={send} /> : null}
      <JudgeReport judge={judge} />
      {isPublished(latest) ? null : <p className="cc-text-meta text-gray-500">A rule or collection can only pin a published version.</p>}
    </aside>
  )
}

/** Import a judge exported from another workspace (format cc.judge/1): creates a draft. Rust validates it like any other body. */
function ImportBox({ send, onCreated }) {
  const [text, setText] = useState('')
  const [errs, setErrs] = useState([])
  const go = async () => {
    setErrs([])
    let doc
    try { doc = JSON.parse(text) } catch { setErrs(['That is not valid JSON.']); return }
    const r = await send('POST', '/api/judge-import', { document: doc })
    if (r.ok) onCreated(r.data.judge && r.data.judge.judge_id); else setErrs(errorLines(r.data))
  }
  return (
    <details className="glass-card p-2" data-testid="judge-import">
      <summary className="cursor-pointer text-xs font-semibold text-gray-200">Import</summary>
      <div className="mt-2 space-y-2">
        <textarea aria-label="Exported judge (JSON)" className={`${INPUT} w-full`} rows={5} value={text} onChange={(e) => setText(e.target.value)} placeholder="Paste an exported judge (format cc.judge/1)" />
        <ErrorList lines={errs} testid="judge-import-errors" />
        <button type="button" className={BTN} disabled={!text.trim()} onClick={go} data-testid="judge-import-go">Import as a draft</button>
      </div>
    </details>
  )
}

/** Where the judge's model comes from: the Judge role in Model connections, never a model picked here. */
export function JudgeModelRole({ provider, model, bindings }) {
  const [q] = useLoad(() => (bindings ? Promise.resolve({ ok: true, data: bindings }) : jget('/api/models/bindings')), [])
  const legacy = provider && provider !== 'default' && provider !== 'stub'
  const d = q.data || {}
  const b = (d.bindings || []).find((x) => x.role === 'judge') || (d.in_force || []).find((x) => x.role === 'judge')
  return (
    <div className="glass-card p-2 text-xs text-gray-200" data-testid="judge-model-role">
      <p className="font-semibold">Model</p>
      {provider === 'stub' ? <p className="cc-text-meta text-gray-500">The stub never calls a model.</p>
        : b ? <p>Uses <span className="font-mono">{b.model}</span> through the Judge role in Model connections.</p>
        : <p className="cc-text-meta text-gray-500">{q.loading ? 'Reading the Judge role...' : 'No Judge role is bound, so the model chosen in Settings > Evaluation is used.'}</p>}
      {legacy ? <p className="cc-text-meta text-amber-300" data-testid="judge-model-legacy">This version names its own model ({provider}{model ? ` / ${model}` : ''}). A new version follows the Judge role.</p> : null}
      <a className="cc-text-meta underline" href={SETTINGS_HREF}>Evaluation settings</a>
    </div>
  )
}

/** The create form: metadata plus the first draft. */
export function JudgeCreate({ schema, onCreated, onClose, send = jsend }) {
  const o = optionsFrom(schema)
  const initial = blankJudge(schema)
  const [form, setForm] = useState(initial)
  const [errs, setErrs] = useState([])
  const [busy, setBusy] = useState(false)
  const models = useKnownModels()
  const dirty = isDirty(initial, form)
  useUnsavedChanges(dirty)
  const go = async () => {
    setBusy(true); setErrs([])
    const r = await send('POST', '/api/judges', createJudgeBody(form))
    setBusy(false)
    if (r.ok) onCreated(r.data.judge && r.data.judge.judge_id); else setErrs(errorLines(r.data))
  }
  return (
    <aside className="glass-card p-4 space-y-3" data-testid="judge-create">
      <div className="flex items-center justify-between"><h3 className="text-sm font-semibold text-gray-100">New judge</h3><button type="button" className={BTN} onClick={onClose}>Cancel</button></div>
      <div className="flex flex-wrap gap-4">
        <Field label="Name" htmlFor="judge-name"><input id="judge-name" className={`${INPUT} w-56`} value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value, slug: form.slug === slugOf(form.name) ? slugOf(e.target.value) : form.slug })} /></Field>
        <Field label="Slug" htmlFor="judge-slug" hint="The metric name its scores carry."><input id="judge-slug" className={`${INPUT} w-56`} value={form.slug} onChange={(e) => setForm({ ...form, slug: e.target.value })} /></Field>
        <Field label="Scope" htmlFor="judge-scope" hint="Org and department scope need an org admin."><Select id="judge-scope" value={form.scope_kind} rows={o.scopes} onChange={(v) => setForm({ ...form, scope_kind: v })} /></Field>
        {form.scope_kind === 'application' || form.scope_kind === 'agent' ? <Field label={`${form.scope_kind} id`} htmlFor="judge-scope-id"><input id="judge-scope-id" className={`${INPUT} w-56`} value={form.scope_id} onChange={(e) => setForm({ ...form, scope_id: e.target.value })} /></Field> : null}
      </div>
      <ImportBox send={send} onCreated={onCreated} />
      <Field label="Description" htmlFor="judge-desc"><input id="judge-desc" className={`${INPUT} w-full`} value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} /></Field>
      <JudgeFields schema={schema} form={form} setForm={setForm} models={models} />
      <ErrorList lines={errs} />
      <button type="button" className={BTN_MAIN} disabled={busy || !form.name.trim() || !form.slug.trim()} onClick={go} data-testid="judge-create-go">Create judge (draft v1)</button>
    </aside>
  )
}

/** The page body once the schema and the list are in. `selected`: '' (none), 'new', or a judge id (its drawer loads itself). */
export function JudgesView({ schema, judges, selected, onSelect, onChanged, send = jsend, drawer = null }) {
  const write = canWrite(schema)
  if (!judges.length && selected !== 'new') {
    return <EmptyState testid="judges-empty" title="No judges yet" body={write ? 'A judge is a named, versioned set of criteria a model scores answers against.' : 'Ask a workspace admin to create a judge.'}
      action={write ? { label: 'Create a judge', onClick: () => onSelect('new') } : null} />
  }
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,32rem)]">
      <div className="space-y-2">
        <div className="flex justify-end">{write ? <button type="button" className={BTN_MAIN} onClick={() => onSelect('new')} data-testid="judge-new">New judge</button> : null}</div>
        <table className="w-full" data-testid="judges-table">
          <thead><tr><Th>Name</Th><Th>Scope</Th><Th>Owner</Th><Th>Latest</Th><Th>Status</Th><Th><span className="sr-only">Open</span></Th></tr></thead>
          <tbody>{judges.map((j) => {
            const r = judgeRow(j)
            return (
              <tr key={r.id} className="border-t border-cc-border" data-testid="judge-row">
                <Td className="text-gray-100">{r.name}{r.system ? <span className="ml-1 cc-text-meta text-gray-500">built-in</span> : null}</Td>
                <Td>{r.scope}</Td><Td>{r.owner}</Td><Td>{r.version}{r.state ? ` ${r.state}` : ''}</Td><Td>{r.status}</Td>
                <Td><button type="button" className={BTN} onClick={() => onSelect(r.id)}>Open</button></Td>
              </tr>)
          })}</tbody>
        </table>
      </div>
      <div>
        {selected === 'new' ? <JudgeCreate schema={schema} send={send} onClose={() => onSelect('')} onCreated={(id) => { onChanged(); onSelect(id || '') }} /> : drawer}
      </div>
    </div>
  )
}

function Drawer({ schema, id, onChanged, onClose }) {
  const [q, reload] = useLoad(() => jget(`/api/judges/${encodeURIComponent(id)}`), [id])
  const [p] = useLoad(() => jget('/api/judge-policy'), [])
  const y = (p.data && p.data.you) || {}
  const you = { canAuthor: !!y.can_author, canApprove: !!y.can_approve, you: y.sub || '' }
  return (
    <LoadState q={q} onRetry={reload} rows={5}>
      {q.data ? <JudgeDetail schema={schema} data={q.data} onClose={onClose} you={you} onChanged={() => { reload(); onChanged() }} /> : null}
    </LoadState>
  )
}

export default function JudgesPage() {
  const [sq, reloadSchema] = useJudgeSchema()
  const [lq, reloadList] = useLoad(() => jget('/api/judges'), [])
  const [selected, setSelected] = useState('')
  const q = { loading: sq.loading || lq.loading, error: sq.error || lq.error }
  const retry = () => { reloadSchema(); reloadList() }
  return (
    <PageShell title="Judges" intro="Named, versioned judges: what scores an answer, with which model, and which version scored a run." schema={sq.data} testid="judges-page">
      <LoadState q={q} onRetry={retry}>
        {sq.data ? <JudgePolicyPanel schema={sq.data} /> : null}
        {sq.data && lq.data ? (
          <JudgesView schema={sq.data} judges={lq.data.judges || []} selected={selected} onSelect={setSelected} onChanged={reloadList}
            drawer={selected && selected !== 'new' ? <Drawer key={selected} schema={sq.data} id={selected} onChanged={reloadList} onClose={() => setSelected('')} /> : null} />
        ) : null}
      </LoadState>
    </PageShell>
  )
}
