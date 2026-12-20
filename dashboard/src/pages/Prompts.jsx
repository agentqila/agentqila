import { useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import PageFrame from '../components/ds/PageFrame'
import EmptyState from '../components/ds/EmptyState'
import Alert from '../components/ds/Alert'
import Modal from '../components/ds/Modal'
import CreateDialog from '../components/ds/CreateDialog'
import ConfirmDialog from '../components/ds/ConfirmDialog'
import CopyField from '../components/ds/CopyField'
import useLoad from '../components/ds/useLoad'
import { useIsAdmin } from '../components/ds/Wf'
import { BTN } from './workspace/panels'
import { isScopeChange } from '../api'
import { promptsApi, r1Api } from '../workspaceApi'
import { OTHER_LABEL, OVERRIDE_WARNING, baseFor, detectVariables, diffLines, earlierVersions, friendlyError, guardWrite, headerExample, headerLabelOptions, labelError, labelOptions, labelRows,
  modeOptions, nameError, namespaceOptions, parseVariables, previewOf, referenceError, rollbackWords, templateBytes, templateError, usedHeaderExample, versionRows, wordsError,
  writeAllowed } from '../ds/prompts'

// Context catalog > Prompts. Versions are immutable; labels (production, staging, ...) are movable pointers to a version. Read-only users see
// everything they may read and no write control; org admins create prompts and versions, move labels and roll a label back. The server
// (Rust core) decides every rule and every permission: this page words the answers. Prompt TEXT is shown only in the version viewer and
// the diff, never in a list, a toast or an error. Fixed-set choices (namespace, label, version) are dropdowns fed by the server.

const INPUT = 'bg-white/5 border border-white/10 rounded px-2 py-1.5 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/40'
const LINK = 'cc-text-meta font-mono text-cyan-300 hover:text-cyan-200'
const TH = 'px-2 py-1 text-left cc-text-meta font-semibold text-gray-400'
const TD = 'px-2 py-1 text-xs text-gray-300 align-top'

export function Chip({ children, testid }) {
  return <span className="inline-block px-1.5 py-0.5 rounded border border-white/15 cc-text-meta font-mono text-gray-300" data-testid={testid}>{children}</span>
}

// The prompts of a namespace: a name, and (for a reader) the labels with their versions. A browse-only row has no versions: it says so.
export function PromptList({ prompts, selected, onSelect }) {
  if (!prompts || prompts.length === 0) return <p className="text-xs text-gray-500" data-testid="prompt-list-empty">No prompts in this namespace yet.</p>
  return (
    <ul className="space-y-1" data-testid="prompt-list" aria-label="Prompts">
      {prompts.map(p => (
        <li key={p.prompt_id}>
          <button type="button" onClick={() => onSelect && onSelect(p.name)} aria-current={selected === p.name ? 'true' : undefined}
            data-testid={`prompt-${p.name}`}
            className={`w-full text-left rounded px-2 py-1.5 border ${selected === p.name ? 'border-cyan-500/40 bg-cyan-500/10' : 'border-white/10 bg-white/[0.02] hover:bg-white/5'}`}>
            <span className="font-mono text-xs text-gray-200">{p.name}</span>{p.mode === 'reference' ? <span className="ml-2"><Chip>reference</Chip></span> : null}
            {p.versions === undefined
              ? <span className="block cc-text-meta text-gray-500">You may see the name only; versions are hidden.</span>
              : <span className="block cc-text-meta text-gray-500">{Array.isArray(p.versions) ? p.versions.length : p.versions} version{(Array.isArray(p.versions) ? p.versions.length : p.versions) === 1 ? '' : 's'}
                {p.labels && Object.keys(p.labels).length ? ` · ${Object.entries(p.labels).map(([l, v]) => `${l} → v${v}`).join(', ')}` : ''}</span>}
          </button>
        </li>
      ))}
    </ul>
  )
}

// Labels are movable pointers. Write controls appear only when `canWrite`.
export function LabelsTable({ rows, canWrite, onRollback, onMove }) {
  if (!rows || rows.length === 0) return <p className="text-xs text-gray-500" data-testid="labels-empty">No label points at a version yet. A label lets a client ask for production or staging instead of a number.</p>
  return (
    <table className="w-full" data-testid="labels-table">
      <caption className="sr-only">Labels: movable pointers to a version</caption>
      <thead><tr><th className={TH}>Label</th><th className={TH}>Points at</th>{canWrite ? <th className={TH}><span className="sr-only">Actions</span></th> : null}</tr></thead>
      <tbody>
        {rows.map(r => (
          <tr key={r.label} className="border-t border-white/5" data-testid={`label-${r.label}`}>
            <td className={`${TD} font-mono`}>{r.label}</td>
            <td className={TD}>Version {r.version}</td>
            {canWrite ? (
              <td className={`${TD} text-right space-x-3`}>
                <button type="button" className={LINK} onClick={() => onMove && onMove(r.label)} aria-label={`Move label ${r.label}`}>Move</button>
                {r.canRollBack ? <button type="button" className="cc-text-meta font-mono text-amber-300" data-testid={`rollback-${r.label}`}
                  aria-label={`Roll back label ${r.label}`} onClick={() => onRollback && onRollback(r.label)}>Roll back</button> : null}
              </td>
            ) : null}
          </tr>
        ))}
      </tbody>
    </table>
  )
}

// Versions are immutable: metadata only, never the text. "View" opens the viewer.
export function VersionsTable({ rows, canWrite, onView, onCompare, onSetLabel, reference }) {
  if (!rows || rows.length === 0) return <p className="text-xs text-gray-500" data-testid="versions-empty">No versions yet.</p>
  return (
    <table className="w-full" data-testid="versions-table">
      <caption className="sr-only">Versions: immutable, newest first</caption>
      <thead><tr><th className={TH}>Version</th><th className={TH}>Labels</th><th className={TH}>Variables</th><th className={TH}>Author</th><th className={TH}>When (UTC)</th><th className={TH}><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>
        {rows.map(v => (
          <tr key={v.number} className="border-t border-white/5" data-testid={`version-${v.number}`}>
            <td className={`${TD} font-mono`}>v{v.number}</td>
            <td className={TD}>{v.labels.length ? v.labels.map(l => <Chip key={l}>{l}</Chip>) : <span className="text-gray-600">none</span>}</td>
            <td className={`${TD} font-mono`}>{v.variables_text}</td>
            <td className={TD}>{v.author || '—'}</td>
            <td className={TD}>{v.when || '—'}</td>
            <td className={`${TD} text-right space-x-3 whitespace-nowrap`}>
              {reference ? <span className="cc-text-meta font-mono text-gray-500" title="content hash">{v.id.slice(0, 12)}</span> : null}
              {reference ? null : <button type="button" className={LINK} onClick={() => onView && onView(v.number)} aria-label={`View text of version ${v.number}`}>View text</button>}
              {v.number > 1 && !reference ? <button type="button" className={LINK} onClick={() => onCompare && onCompare(v.number)} aria-label={`Compare version ${v.number} with the one before`}>Compare</button> : null}
              {canWrite ? <button type="button" className={LINK} onClick={() => onSetLabel && onSetLabel(v.number)} aria-label={`Point a label at version ${v.number}`}>Set label</button> : null}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

// The text of a template with its {{variables}} marked. Read-only: it never changes the text.
export function VariablePreview({ template, schema }) {
  const cut = useMemo(() => previewOf(template, schema), [template, schema])
  const d = useMemo(() => detectVariables(cut.text), [cut])
  return (
    <div data-testid="variable-preview">
      {cut.truncated ? <p className="cc-text-meta text-amber-300 mb-1" data-testid="preview-truncated" role="note">Preview truncated: showing the first part only (the limit is {cut.limit.toLocaleString('en-US')} bytes). The full text is not shown.</p> : null}
      <pre className="whitespace-pre-wrap break-words rounded border border-white/10 bg-black/30 px-3 py-2 text-[12px] font-mono text-gray-200 max-h-64 overflow-y-auto">
        {d.segments.map((s, i) => (s.variable ? <mark key={i} className="bg-cyan-500/25 text-cyan-100 rounded px-0.5" data-testid="variable-mark">{s.text}</mark> : <span key={i}>{s.text}</span>))}
      </pre>
      <p className="mt-1 cc-text-meta text-gray-400" data-testid="variable-list">
        {d.variables.length ? `Variables: ${d.variables.join(', ')}` : 'No variables.'}
      </p>
    </div>
  )
}

export function DiffView({ from, to, fromText, toText }) {
  const d = useMemo(() => diffLines(fromText, toText), [fromText, toText])
  if (d.tooLarge) return <p className="text-xs text-amber-300" data-testid="diff-too-large">These two versions differ too much to compare line by line here. Open each one in the viewer.</p>
  if (d.changed === 0) return <p className="text-xs text-gray-400" data-testid="diff-same">Version {to} has the same text as version {from}.</p>
  return (
    <div data-testid="diff-view">
      <p className="cc-text-meta text-gray-400 mb-1">Version {from} → version {to}: {d.changed} changed line{d.changed === 1 ? '' : 's'}</p>
      <pre className="rounded border border-white/10 bg-black/30 text-[12px] font-mono max-h-80 overflow-auto">
        {d.rows.map((r, i) => (
          <div key={i} data-kind={r.kind} className={r.kind === 'add' ? 'bg-emerald-500/15 text-emerald-100' : r.kind === 'del' ? 'bg-red-500/15 text-red-100' : 'text-gray-400'}>
            <span aria-hidden="true">{r.kind === 'add' ? '+ ' : r.kind === 'del' ? '- ' : '  '}</span>
            <span className="sr-only">{r.kind === 'add' ? 'added: ' : r.kind === 'del' ? 'removed: ' : 'unchanged: '}</span>{r.text}
          </div>
        ))}
      </pre>
    </div>
  )
}

// The X-AQ-Prompt header a client sends to use this prompt through the gateway, with a label dropdown.
export function HeaderExample({ name, labels, variables, schema, label, onLabel }) {
  const choices = headerLabelOptions(schema, labels)
  const text = headerExample(name, { label, variables })
  return (
    <section className="space-y-2" data-testid="header-example">
      <h3 className="text-xs font-semibold text-gray-300">Use it through the gateway</h3>
      <p className="cc-text-meta text-gray-500">Send this header with a request to the proxy. The text goes first in the request&apos;s system text. Nothing changes without the header.</p>
      <label className="flex items-center gap-2 text-xs text-gray-400">Label
        <select className={INPUT} value={label} onChange={e => onLabel && onLabel(e.target.value)} data-testid="header-label">
          {choices.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
      </label>
      {text ? <CopyField value={text} multiline label="Header" testid="header-copy" /> : null}
    </section>
  )
}

// The editor of a new version: the text, with variables found and marked as you type, the size against the limit, and why it cannot be saved.
export function VersionEditor({ schema, start, onSave, onClose }) {
  const [text, setText] = useState(start || '')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const pending = useRef(false)
  const problem = templateError(text, schema)
  const max = schema && Number.isInteger(schema.max_template_bytes) ? schema.max_template_bytes : null
  const bytes = templateBytes(text)
  const save = async e => {
    e.preventDefault()
    if (problem || pending.current) return
    pending.current = true
    setBusy(true); setErr('')
    try { const out = await onSave(text); onClose && onClose(out) } catch (x) {
      if (!isScopeChange(x)) setErr(friendlyError(x, schema))
      pending.current = false
      setBusy(false)
    }
  }
  return (
    <Modal title="New version" onClose={() => onClose && onClose()} testid="version-editor" wide>
      <form onSubmit={save} noValidate>
        <div className="px-5 py-4 space-y-3">
          <label className="block text-xs text-gray-400" htmlFor="prompt-text">Prompt text
            <span className="block cc-text-meta text-gray-600">Write a variable as {'{{name}}'}. A new version never changes an old one; if the text is the same as an existing version, that version is used.</span>
          </label>
          <textarea id="prompt-text" className={`${INPUT} w-full font-mono`} rows={10} value={text} onChange={e => setText(e.target.value)} spellCheck={false} data-testid="prompt-text" />
          {schema && schema.secret_scan && schema.secret_scan.override_on === true ? <Alert tone="warn" testid="override-warning">{OVERRIDE_WARNING}</Alert> : null}
          <p className="cc-text-meta text-gray-500" data-testid="byte-count">{bytes.toLocaleString('en-US')}{max ? ` of ${max.toLocaleString('en-US')}` : ''} bytes</p>
          {text ? <VariablePreview template={text} schema={schema} /> : null}
          {problem && text ? <p className="cc-text-meta text-red-300" data-testid="editor-problem" role="alert">{problem}</p> : null}
          {err ? <Alert>{err}</Alert> : null}
        </div>
        <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
          <button type="button" onClick={() => onClose && onClose()} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Cancel</button>
          <button type="submit" disabled={!!problem || busy} data-testid="save-version"
            className="px-3 py-1.5 rounded bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 text-xs font-semibold disabled:opacity-50">{busy ? 'Working…' : 'Save version'}</button>
        </div>
      </form>
    </Modal>
  )
}

// Reference mode: a version is reported by the content hash and variables the owner's CI computed (prompt_registry.content_hash); no text
// is ever typed or sent here.
export function ReportVersion({ schema, onSave, onClose }) {
  const [hash, setHash] = useState('')
  const [vars, setVars] = useState('')
  const [ref, setRef] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const pending = useRef(false)
  const problem = referenceError(hash.trim(), vars, ref.trim())
  const save = async e => {
    e.preventDefault()
    if (problem || pending.current) return
    pending.current = true
    setBusy(true); setErr('')
    try { const out = await onSave(hash.trim(), parseVariables(vars), ref.trim()); onClose && onClose(out) } catch (x) {
      if (!isScopeChange(x)) setErr(friendlyError(x, schema))
      pending.current = false
      setBusy(false)
    }
  }
  return (
    <Modal title="Report a version" onClose={() => onClose && onClose()} testid="report-version">
      <form onSubmit={save} noValidate>
        <div className="px-5 py-4 space-y-3 text-xs text-gray-300">
          <p className="cc-text-meta text-gray-500">The text stays in your own git or secrets store. Your CI computes the hash and variables from it (prompt_registry.content_hash) and reports them here; the registry never sees the text.</p>
          <label className="block">Content hash
            <input className={`${INPUT} w-full mt-1 font-mono`} value={hash} onChange={e => setHash(e.target.value)} spellCheck={false} data-testid="report-hash" /></label>
          <label className="block">Variables <span className="text-gray-500">(comma-separated; empty when none)</span>
            <input className={`${INPUT} w-full mt-1 font-mono`} value={vars} onChange={e => setVars(e.target.value)} spellCheck={false} data-testid="report-variables" /></label>
          <label className="block">Source reference <span className="text-gray-500">(optional: a git tag or commit)</span>
            <input className={`${INPUT} w-full mt-1 font-mono`} value={ref} onChange={e => setRef(e.target.value)} spellCheck={false} data-testid="report-ref" /></label>
          {problem && hash ? <p className="cc-text-meta text-red-300" role="alert">{problem}</p> : null}
          {err ? <Alert>{err}</Alert> : null}
        </div>
        <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
          <button type="button" onClick={() => onClose && onClose()} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Cancel</button>
          <button type="submit" disabled={!!problem || busy} data-testid="save-report"
            className="px-3 py-1.5 rounded bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 text-xs font-semibold disabled:opacity-50">{busy ? 'Working…' : 'Report version'}</button>
        </div>
      </form>
    </Modal>
  )
}

// The text of one version (the only place prompt text is read) and, on request, its diff against the one before.
function ViewerDialog({ namespace, name, number, compare, schema, onClose }) {
  const [{ data, error }] = useLoad(() => Promise.all([promptsApi.resolve(namespace, name, number),
    compare && number > 1 ? promptsApi.resolve(namespace, name, number - 1) : Promise.resolve(null)]), [namespace, name, number, compare])
  return (
    <Modal title={`${name} · version ${number}${compare ? ` compared with ${number - 1}` : ''}`} onClose={() => onClose()} testid="version-viewer" wide>
      <div className="px-5 py-4 space-y-3">
        {error ? <Alert>{error}</Alert> : !data ? <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</p>
          : compare && data[1] ? <DiffView from={number - 1} to={number} fromText={data[1].template} toText={data[0].template} />
            : <VariablePreview template={data[0].template} schema={schema} />}
      </div>
    </Modal>
  )
}

function MoveLabelDialog({ detail, schema, start, onSubmit, onClose }) {
  const first = start && typeof start === 'object' ? start : { label: start || '', version: '' }
  const [label, setLabel] = useState(first.label || '')
  const [typed, setTyped] = useState('')
  const [version, setVersion] = useState(first.version === '' ? '' : String(first.version))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const pending = useRef(false)
  const options = labelOptions(schema, detail.labels)
  const chosen = label === OTHER_LABEL ? typed : label
  const problem = label === '' ? 'Choose a label.' : labelError(chosen, schema)
  const versions = versionRows(detail)
  const go = async e => {
    e.preventDefault()
    if (problem || !version || pending.current) return
    pending.current = true
    setBusy(true); setErr('')
    try { const out = await onSubmit(chosen, Number(version)); onClose(out) } catch (x) {
      if (!isScopeChange(x)) setErr(friendlyError(x, schema))
      pending.current = false
      setBusy(false)
    }
  }
  return (
    <Modal title="Point a label at a version" onClose={() => onClose()} testid="label-dialog">
      <form onSubmit={go} noValidate>
        <div className="px-5 py-4 space-y-3 text-xs text-gray-300">
          <label className="block">Label
            <select className={`${INPUT} w-full mt-1`} value={label} onChange={e => setLabel(e.target.value)} data-testid="label-select">
              <option value="">Choose…</option>
              {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </label>
          {label === OTHER_LABEL ? <label className="block">New label name
            <input className={`${INPUT} w-full mt-1 font-mono`} value={typed} onChange={e => setTyped(e.target.value)} data-testid="label-typed" /></label> : null}
          <label className="block">Version
            <select className={`${INPUT} w-full mt-1`} value={version} onChange={e => setVersion(e.target.value)} data-testid="version-select">
              <option value="">Choose…</option>
              {versions.map(v => <option key={v.number} value={v.number}>{`Version ${v.number}`}</option>)}
            </select>
          </label>
          {problem && label !== '' ? <p className="cc-text-meta text-red-300" role="alert">{problem}</p> : null}
          {err ? <Alert>{err}</Alert> : null}
        </div>
        <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
          <button type="button" onClick={() => onClose()} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Cancel</button>
          <button type="submit" disabled={!!problem || !version || busy} className="px-3 py-1.5 rounded bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 text-xs font-semibold disabled:opacity-50">{busy ? 'Working…' : 'Move label'}</button>
        </div>
      </form>
    </Modal>
  )
}

// Rollback: a confirm dialog that says a label moves back and nothing is deleted.
export function RollbackBody({ label, from, to, options, onTo }) {
  return (
    <div className="space-y-2">
      <label className="block text-xs text-gray-400">Roll back to
        <select className={`${INPUT} w-full mt-1`} value={to} onChange={e => onTo && onTo(Number(e.target.value))} data-testid="rollback-to">
          {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
      </label>
      <p data-testid="rollback-words">{rollbackWords(label, from, to)}</p>
    </div>
  )
}

function RollbackDialog({ detail, schema, label, onSubmit, onClose }) {
  const options = earlierVersions(detail, label)
  const from = detail.labels[label]
  const [to, setTo] = useState(options.length ? options[0].value : 0)
  return (
    <ConfirmDialog title={`Roll back ${label}`} confirmLabel="Roll back" confirmDisabled={!rollbackWords(label, from, to)}
      body={<RollbackBody label={label} from={from} to={to} options={options} onTo={setTo} />}
      onConfirm={() => onSubmit(label, to)} onClose={onClose} />
  )
}

function Detail({ namespace, name, schema, isAdmin, flash }) {
  const [{ data: detail, error, loading }, reload] = useLoad(() => promptsApi.detail(namespace, name), [namespace, name])
  const [dialog, setDialog] = useState(null)
  const [headerLabel, setHeaderLabel] = useState('latest')
  const [problem, setProblem] = useState('')
  const [draft, setDraft] = useState('')
  useEffect(() => { setDialog(null); setProblem(''); setHeaderLabel('latest'); setDraft('') }, [namespace, name])
  if (error) return <Alert>{error}</Alert>
  if (loading || !detail) return <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</p>
  const versions = versionRows(detail)
  // write controls: the admin role AND the server's own manage decision for this prompt
  const canWrite = writeAllowed(isAdmin, detail.can_manage)
  const done = (msg) => out => { setDialog(null); if (out) { flash(msg); reload() } }
  // Every write goes through guardWrite: a refusal reaches the dialog already in words (never the server's raw code). A stale `base` (409)
  // closes the dialog, shows the words and reloads: the write is never sent again with the refreshed base, so the person sees what changed first.
  const guard = fn => guardWrite(fn, schema, w => { setDialog(null); setProblem(w.message); reload() }, isScopeChange)
  const newest = versions.length ? versions[0].number : 0
  const pointed = detail.labels && detail.labels[headerLabel] ? versions.find(v => v.number === detail.labels[headerLabel]) : versions[0]
  const reference = detail.mode === 'reference'
  return (
    <div className="space-y-5" data-testid="prompt-detail">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-sm font-bold text-white font-mono">{detail.name}</h2>
        <span data-testid="prompt-mode"><Chip>{reference ? 'reference: text in your own store' : 'inline: text in the registry'}</Chip></span>
        {canWrite ? <button type="button" className={`${BTN} ml-auto`} onClick={() => setDialog({ kind: reference ? 'report' : 'version' })} data-testid="new-version">{reference ? '+ Report a version' : '+ New version'}</button> : null}
      </div>
      {problem ? <Alert>{problem}</Alert> : null}
      {!canWrite ? <p className="cc-text-meta text-gray-500" data-testid="read-only-note">You can read this prompt. Changing it needs manage access to this namespace.</p> : null}
      <section className="space-y-2"><h3 className="text-xs font-semibold text-gray-300">Labels <span className="font-normal text-gray-500">(movable pointers)</span></h3>
        <LabelsTable rows={labelRows(detail, schema)} canWrite={canWrite} onMove={l => setDialog({ kind: 'label', label: l })} onRollback={l => setDialog({ kind: 'rollback', label: l })} /></section>
      <section className="space-y-2"><h3 className="text-xs font-semibold text-gray-300">Versions <span className="font-normal text-gray-500">(immutable: a version never changes)</span></h3>
        <VersionsTable rows={versions} canWrite={canWrite} onView={n => setDialog({ kind: 'view', number: n })} onCompare={n => setDialog({ kind: 'view', number: n, compare: true })}
          onSetLabel={n => setDialog({ kind: 'label', label: '', version: n })} reference={reference} /></section>
      {newest && reference ? <section className="space-y-2" data-testid="used-header">
        <h3 className="text-xs font-semibold text-gray-300">Record the version your app used</h3>
        <p className="cc-text-meta text-gray-500">The gateway never puts a reference prompt&apos;s text into a request (X-AQ-Prompt is refused). Your app sends its own text and this header; the trace records the version and hash only.</p>
        <CopyField value={usedHeaderExample(detail.name, newest)} label="Header" testid="used-header-copy" /></section> : null}
      {newest && !reference ? <HeaderExample name={detail.name} labels={detail.labels} variables={pointed ? pointed.variables : []} schema={schema} label={headerLabel} onLabel={setHeaderLabel} /> : null}
      {dialog && dialog.kind === 'version' ? <VersionEditor schema={schema} start={draft} onSave={t => { setDraft(t); return guard(() => promptsApi.addVersion(namespace, name, t, baseFor(detail, 'addVersion'))) }}
        onClose={out => { setDraft(''); done('Version saved')(out) }} /> : null}
      {dialog && dialog.kind === 'report' ? <ReportVersion schema={schema}
        onSave={(h, vs, ref) => guard(() => promptsApi.reportVersion(namespace, name, h, vs, ref, baseFor(detail, 'addVersion')))} onClose={done('Version reported')} /> : null}
      {dialog && dialog.kind === 'view' ? <ViewerDialog namespace={namespace} name={name} number={dialog.number} compare={!!dialog.compare} schema={schema} onClose={() => setDialog(null)} /> : null}
      {dialog && dialog.kind === 'label' ? <MoveLabelDialog detail={detail} schema={schema} start={{ label: dialog.label, version: dialog.version || '' }}
        onSubmit={(l, v) => guard(() => promptsApi.setLabel(namespace, name, l, v, baseFor(detail, 'setLabel', l)))} onClose={done('Label moved')} /> : null}
      {dialog && dialog.kind === 'rollback' ? <RollbackDialog detail={detail} schema={schema} label={dialog.label}
        onSubmit={(l, to) => guard(() => promptsApi.rollback(namespace, name, l, to, baseFor(detail, 'rollback', l)))} onClose={done('Label rolled back')} /> : null}
    </div>
  )
}

export default function Prompts() {
  const isAdmin = useIsAdmin()
  const [params, setParams] = useSearchParams()
  const [{ data: tree, error: treeError }] = useLoad(() => r1Api.tree(), [])
  const [{ data: schema }] = useLoad(() => promptsApi.schema().catch(() => null), [])
  const options = useMemo(() => namespaceOptions(tree), [tree])
  const wanted = params.get('namespace') || ''
  const unknownNamespace = !!wanted && !!tree && !options.some(o => o.value === wanted)   // a link to a namespace this person cannot see
  const namespace = unknownNamespace ? '' : wanted
  const name = namespace ? params.get('prompt') || '' : ''
  const [{ data: listed, error: listError, loading }, reloadList] = useLoad(() => (namespace ? promptsApi.list(namespace) : Promise.resolve(null)), [namespace])
  const prompts = listed ? listed.prompts : null
  const [creating, setCreating] = useState(false)
  const [msg, setMsg] = useState('')
  const set = (k, v) => setParams(p => { const n = new URLSearchParams(p); if (v) n.set(k, v); else n.delete(k); if (k === 'namespace') n.delete('prompt'); return n }, { replace: true })
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Prompts</h1>} testid="prompts-page"
      about="Versioned system and template prompts. A version never changes; a label such as production points at a version and can move. Do not register end-user text."
      actions={writeAllowed(isAdmin, listed && listed.can_manage) ? <button type="button" className={BTN} onClick={() => setCreating(true)} data-testid="new-prompt">+ New prompt</button> : null}>
      {msg ? <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{msg}</p> : null}
      {treeError ? <Alert>{treeError}</Alert> : null}
      {unknownNamespace ? <Alert tone="warn">The namespace in this link is not one you can see. Choose another below.</Alert> : null}
      <label className="flex items-center gap-2 text-xs text-gray-400">Namespace
        <select className={INPUT} value={namespace} onChange={e => set('namespace', e.target.value)} data-testid="namespace-select">
          <option value="">Choose…</option>
          {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
      </label>
      {!namespace ? <EmptyState testid="prompts-pick" title="Choose a namespace" body="Prompts live in a catalog namespace; who may read or change one follows the catalog's access rules." />
        : listError ? <Alert>{listError}</Alert>
          : (
            <div className="grid gap-4 md:grid-cols-[16rem_1fr]">
              <div>{loading && !prompts ? <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</p> : <PromptList prompts={prompts || []} selected={name} onSelect={n => set('prompt', n)} />}</div>
              <div>{name ? <Detail namespace={namespace} name={name} schema={schema} isAdmin={isAdmin} flash={setMsg} /> : <p className="text-xs text-gray-500">Choose a prompt to see its versions and labels.</p>}</div>
            </div>
          )}
      {creating ? (
        <CreateDialog title="New prompt" submitLabel="Create" values={{ mode: 'inline' }} fields={[
          { name: 'name', label: 'Name', type: 'text', required: true, help: 'Lower-case letters, digits, _ and -, starting with a letter (up to 64).', validate: v => nameError(String(v).trim(), schema) || null },
          { name: 'mode', label: 'Where the text lives', type: 'select', required: true, options: modeOptions(schema),
            help: 'Fixed for the life of the prompt. Reference: the registry keeps only hashes, variables and labels. Register system and template prompts only, never end-user text.' }]}
          onSubmit={v => promptsApi.create(namespace, String(v.name).trim(), v.mode === 'reference' ? 'reference' : undefined).catch(e => { throw isScopeChange(e) ? e : wordsError(e, schema) })}
          onClose={out => { setCreating(false); if (out) { setMsg('Prompt created'); reloadList() } }} />
      ) : null}
    </PageFrame>
  )
}
