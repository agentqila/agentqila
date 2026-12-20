import React, { useCallback, useEffect, useRef, useState } from 'react'
import Alert from '../Alert'
import ConfirmDialog from '../ConfirmDialog'
import Guide from '../Guide'
import Modal from '../Modal'
import useLoad from '../useLoad'
import useUnsavedChanges from '../useUnsavedChanges'
import { useStore } from '../../../store'
import { DashboardBody, DashboardFooter, FilterBar } from './DashboardView'
import AddWidgetDrawer from './AddWidgetDrawer'
import { windowOptions } from '../../../ds/widgets'
import { fetchSchema, orgPageWorkspace } from '../../../ds/widgetsApi'
import * as API from '../../../ds/widgetEditApi'
import * as E from '../../../ds/widgetEditor'

const BTN = 'px-2.5 py-1 rounded border border-white/30 text-xs font-mono text-gray-100 hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed'
const PRIMARY = 'px-2.5 py-1 rounded cc-accent-solid text-xs font-mono font-semibold disabled:opacity-40 disabled:cursor-not-allowed'
const SELECT = 'bg-white/5 border border-white/30 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/40'
const Passthrough = ({ children }) => <>{children}</>

const unwrap = (r) => { if (!r.ok) throw new Error(r.error.message); return r.data }
const seeded = (q, v) => (q.data || !v ? q : { loading: false, data: v, error: '' })

/* <EditableDashboardView page /> : the dashboard of Overview, Control Tower and Cost (the widget dashboards), with editing. It loads the
   page's dashboards (GET /api/dashboards?page=) and the schema and draws: the filter bar (the time ranges of schema.windows, their
   labels shown, their ids sent), the dashboard picker, the editing toolbar (Add widget, Edit, Export, Import, Duplicate; Set as default
   and Delete for a workspace admin), the page's regions, guide and footer, and the page's own panels and overrides.
   Props:
     page; initialFilter ({range}), or filter + onFilterChange (a page that owns the range, e.g. Control Tower's window);
     hideFilterBar; windowIds (the ranges the page offers); scopeOptions; panels ({name: Component}); overrides ({widgetId: Component});
     Provider (wraps the body with the page's reads: <Provider range filter>); fetcher / pollMs (each widget); toolbar (extra node in the header);
     bare (no filter bar, guide or footer: the widgets and their toolbar only, e.g. inside Control Tower's page);
     isAdmin, editApi, initial ({list, dashboard, schema}: seeds a render test; the page never passes it).
   Editing:
     Edit / Add widget  a workspace admin on a curated dashboard (Overview, Control tower, Cost): the workspace copy is made at once
                 ("<Title>: my copy", POST my-copy; an existing copy of that curated dashboard is reused, never a second one) and the
                 action continues on the copy, in edit mode, with the note "Editing your copy of <Title>. The original stays unchanged."
                 The curated original stays a read-only Rust constant. A workspace dashboard is edited in place.
     Non-admin   no edit controls, only the note "Only workspace admins can edit dashboards" (the server still answers 403 to a write)
     Reset to original  a copy of a curated dashboard: replaces the copy's content by the curated layout (POST adopt-original,
                 version-checked), after a confirm
     draft       every edit (add, drag, resize, remove, rename) stays in the draft until Save; Reset restores the saved copy
     Save        workspace admins only; sends expected_version; a 409 shows "Changed by someone else: Reload"
     Done        with unsaved edits asks Keep editing / Discard / Save; leaving the page with unsaved edits asks too (useUnsavedChanges)
     Original changed  a copy of a curated dashboard whose original has a newer version: Compare, "Reset to the new original"
                 (POST adopt-original) or "Keep my version" (PUT acknowledge_original)
   The Rust schema decides every dropdown; the server validates every spec again. */
export default function EditableDashboardView({ page, initialFilter, filter: controlled, onFilterChange, hideFilterBar, windowIds, scopeOptions, panels, overrides, Provider, fetcher, pollMs, toolbar, bare, isAdmin, editApi, initial }) {
  const A = { ...API, fetchSchema, ...(editApi || {}) }
  const storeAdmin = useStore((s) => (s.catalogContext && s.catalogContext.role === 'admin') || (s.user && s.user.role === 'admin'))
  const admin = isAdmin === undefined ? !!storeAdmin : isAdmin
  const [own, setOwn] = useState(() => ({ range: '7d', ...(initialFilter || {}) }))
  const filter = controlled || own
  const setFilter = onFilterChange || setOwn
  const [asOf, setAsOf] = useState('')
  const onResult = useCallback((r) => { if (r && r.asOf) setAsOf((c) => (!c || r.asOf > c ? r.asOf : c)) }, [])
  const [listLoad, reloadList] = useLoad(() => A.fetchPageList(page).then(unwrap), [page])
  const list = seeded(listLoad, initial && initial.list)
  const [schemaLoad] = useLoad(() => A.fetchSchema(), [])
  const schemaQ = seeded(schemaLoad, initial && initial.schema)
  const [pick, setPick] = useState(null)
  const targetId = pick || (list.data ? (list.data.default || `curated:${page}`) : null)
  const [dashLoad, reloadDash] = useLoad(() => (targetId ? A.fetchDashboard(targetId).then(unwrap) : Promise.resolve(null)), [targetId])
  const [ed, setEd] = useState(() => (initial && initial.dashboard ? E.fromDashboard(initial.dashboard) : null))
  const [editing, setEditing] = useState(false)
  const [modal, setModal] = useState(null)
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)
  const [curatedQ, setCuratedQ] = useState(null)
  const edRef = useRef(ed)
  edRef.current = ed
  const schema = schemaQ.data || null
  const dirty = E.isDirty(ed)
  useUnsavedChanges(dirty)

  // A loaded dashboard becomes the editor state, unless the user already has unsaved edits on that very dashboard.
  useEffect(() => {
    const d = dashLoad.data
    if (!d) return
    const cur = edRef.current
    if (cur && cur.id === d.id && E.isDirty(cur)) return
    setEd(E.fromDashboard(d))
  }, [dashLoad.data]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {   // the "Editing your copy" note is brief: it fades after a few seconds
    if (!notice || !notice.brief) return undefined
    const t = setTimeout(() => setNotice((n) => (n === notice ? null : n)), 7000)
    return () => clearTimeout(t)
  }, [notice])

  useEffect(() => {   // the live curated dashboard, to compare against when a copy's original changed
    let live = true
    if (ed && E.showsOriginalChanged(ed)) A.fetchDashboard(`curated:${ed.curatedKey}`).then((r) => { if (live && r.ok) setCuratedQ(r.data) })
    return () => { live = false }
  }, [ed && ed.id, ed && ed.curatedChanged, ed && ed.version]) // eslint-disable-line react-hooks/exhaustive-deps

  const fail = (error, extra) => setNotice({ tone: 'error', title: error.message, errors: error.errors, reload: error.offerReload, ...extra })
  const ok = (text) => setNotice({ tone: 'ok', title: text })
  const guard = (next) => { if (E.isDirty(edRef.current)) setModal({ type: 'unsaved', then: next }); else next() }

  const save = async () => {
    const g = E.saveGate({ isAdmin: admin, readOnly: ed.readOnly, dirty })
    if (!g.allowed) { setNotice({ tone: 'warn', title: g.reason }); return false }
    setBusy(true)
    const r = await A.saveDashboard(ed)
    setBusy(false)
    if (!r.ok) { fail(r.error); return false }
    setEd(E.markSaved(ed, r.data)); ok(`Saved ${r.data.name || 'the dashboard'}.`); reloadList()
    return true
  }
  const reload = async () => {
    const r = await A.fetchDashboard(ed.id)
    if (!r.ok) return fail(r.error)
    setEd(E.fromDashboard(r.data)); setNotice({ tone: 'info', title: 'Reloaded the latest saved version. Your unsaved edits were dropped.' })
  }
  const reset = () => { setEd(E.resetDraft(ed)); setNotice({ tone: 'info', title: 'Restored the last saved version.' }) }

  const editNow = (thenAdd) => { setEditing(true); if (thenAdd) setModal({ type: 'add' }) }
  // Any edit intent on a curated dashboard (admin): make or reuse this workspace's copy, continue on it, in edit mode.
  const access = E.editAccess({ isAdmin: admin, readOnly: ed ? ed.readOnly : false })
  const withCopy = async (intent) => {
    const title = E.originalTitle(ed.savedName)
    setBusy(true)
    const r = await A.myCopy(ed.id)
    setBusy(false)
    if (!r.ok) return fail(r.error)
    setEd(E.fromDashboard(r.data)); setPick(r.data.id); reloadList()
    setEditing(true)
    if (intent === 'add') setModal({ type: 'add' })
    setNotice({ tone: 'info', brief: true, title: E.copyNote(title) })
  }
  const beginEdit = () => { if (access === 'copy') withCopy('edit'); else if (access === 'edit') editNow(false) }
  const addWidget = () => { if (access === 'copy') withCopy('add'); else if (access === 'edit') editNow(true) }
  // One click: the server names the copy (no name is sent) and the original stays read-only.
  const duplicate = async (then) => {
    setBusy(true)
    const r = await A.duplicateDashboard({ id: ed.id, page: ed.page || page })
    setBusy(false)
    setModal(null)
    if (!r.ok) return fail(r.error)
    setEd(E.fromDashboard(r.data)); setPick(r.data.id); reloadList()
    if (then) then(r.data)
    else ok(`Duplicated to ${r.data.name}. The original stays as it was.`)
  }
  const done = () => guard(() => setEditing(false))
  const choose = (id) => guard(() => { setEditing(false); setEd(null); setPick(id) })

  const setDefault = async () => {
    const r = await A.setDefaultDashboard(ed.id)
    if (!r.ok) return fail(r.error)
    reloadList(); ok(ed.readOnly ? 'The curated dashboard is the default again.' : `${ed.savedName} is now the default for everyone in this workspace.`)
  }
  const csv = async (spec) => {
    const r = await A.widgetCsv(spec, filter)
    if (!r.ok) return fail(r.error)
    A.downloadText(r.filename, r.data, 'text/csv'); ok(`Downloaded ${r.filename}.`)
  }
  const openExport = async () => {
    if (dirty) {
      const doc = { format: 'cc-dashboard', format_version: 1, page: ed.page || page, name: ed.draftName, curated_key: ed.curatedKey, spec: ed.draft }
      return setModal({ type: 'export', text: JSON.stringify(doc, null, 2), note: 'This includes your unsaved edits.' })
    }
    const r = await A.exportDashboard(ed.id)
    if (!r.ok) return fail(r.error)
    setModal({ type: 'export', text: JSON.stringify(r.data, null, 2), note: 'This is the definition the product stores. Import it into another workspace to share the layout.' })
  }
  // "The original changed": keep the copy as it is (PUT acknowledge_original) or replace it by the new original (POST adopt-original).
  const afterOriginal = (data, text, keepDraft) => {
    const next = E.fromDashboard(data)
    setEd(keepDraft ? { ...next, draft: edRef.current.draft, draftName: edRef.current.draftName } : next)
    setCuratedQ(null); reloadList(); ok(text)
  }
  const keepMine = async () => {
    setModal(null); setBusy(true)
    const r = await A.keepMyVersion(ed)
    setBusy(false)
    if (!r.ok) return fail(r.error)
    afterOriginal(r.data, 'Kept your version. The notice is gone until the original changes again.', true)
  }
  const adopt = async () => {
    setBusy(true)
    const r = await A.adoptOriginal(ed)
    setBusy(false)
    if (!r.ok) { fail(r.error); return }
    afterOriginal(r.data, 'Reset to the original. Your copy now has the original layout.', false)
  }

  const retry = (fn) => <button type="button" className={BTN} data-testid="dash-retry" onClick={fn}>Retry</button>
  if (list.error) return <div data-testid="dashboard-view" data-page={page} data-state="error" className="space-y-3">{toolbar}<Alert tone="error" title="Could not load the dashboard" testid="dash-error" action={retry(reloadList)}>{list.error}. Switch to Standard to use the page as before.</Alert></div>
  if (dashLoad.error && !ed) return <div data-testid="dashboard-view" data-page={page} data-state="error" className="space-y-3">{toolbar}<Alert tone="error" title="Could not load this dashboard" testid="dash-error" action={retry(reloadDash)}>{dashLoad.error}. Switch to Standard to use the page as before.</Alert></div>
  if (!ed) return <div data-testid="dashboard-view" data-page={page} data-state="loading" aria-busy="true" className="text-gray-500 font-mono text-sm">{toolbar}Loading dashboard…</div>

  const canReset = E.canResetToOriginal(ed, admin)
  const gate = E.saveGate({ isAdmin: admin, readOnly: ed.readOnly, dirty })
  const all = (list.data && list.data.dashboards) || []
  const isDefault = !!list.data && list.data.default === ed.id
  const body = ed.draft || {}
  const wins = windowOptions(schema, windowIds)
  const range = wins.some((w) => w.id === filter.range) ? filter.range : (wins.find((w) => w.id === body.default_window) || wins[0] || { id: filter.range }).id
  const eff = range === filter.range ? filter : { ...filter, range }
  const curatedKey = ed.curatedKey || (String(ed.id).startsWith('curated:') ? String(ed.id).slice(8) : '')
  const view = { id: ed.id, curated_key: curatedKey, spec: ed.draft }
  const Wrap = Provider || Passthrough
  // Shared mode, an organization-level page: the widget routes are per workspace, so the figures are that workspace's, not the organization's.
  const orgWs = orgPageWorkspace()
  const orgNote = orgWs ? <Alert tone="warn" testid="dash-org-scope-note">The widgets of this organization-level page read one workspace ({orgWs.name}), not the whole organization. The organization totals are in the Classic view.</Alert> : null
  const edit = editing && !ed.readOnly ? { onLayout: (l) => setEd((cur) => (cur ? E.applyLayout(cur, l) : cur)), onRemove: (id) => setEd((cur) => E.removeWidget(cur, id)) } : undefined
  const widgets = E.draftWidgets(ed)

  const bar = (
    <div className="flex flex-wrap items-center justify-between gap-2" data-testid="dash-editbar">
      <div className="flex flex-wrap items-center gap-2 min-w-0">
        {editing ? (
          <input aria-label="Dashboard name" data-testid="dash-name-input" value={ed.draftName} maxLength={80} onChange={(e) => setEd(E.setName(ed, e.target.value))} className={`${SELECT} w-56`} />
        ) : (
          <label className="flex items-center gap-1 text-xs font-mono text-gray-400">Dashboard
            <select aria-label="Dashboard" data-testid="dash-picker" className={SELECT} value={ed.id} onChange={(e) => choose(e.target.value)}>
              {!all.some((d) => d.id === ed.id) ? <option value={ed.id}>{ed.draftName || 'Dashboard'}</option> : null}
              {all.map((d) => <option key={d.id} value={d.id}>{d.name}{d.read_only ? ' (curated)' : ''}{list.data && list.data.default === d.id ? ' · default' : ''}</option>)}
            </select>
          </label>
        )}
        {ed.readOnly ? <span className="px-1.5 py-0.5 rounded border border-white/20 text-xs font-mono text-gray-400" data-testid="dash-readonly">curated, read-only</span> : null}
        {canReset && !ed.curatedChanged ? <span className="px-1.5 py-0.5 rounded border border-white/20 text-xs font-mono text-gray-400" data-testid="dash-copy-badge">your copy</span> : null}
        {dirty ? <span role="status" data-testid="dash-unsaved" className="px-2 py-0.5 rounded-full border border-amber-500/40 bg-amber-500/10 text-xs font-mono text-amber-200">Unsaved changes</span> : null}
      </div>
      <div className="flex flex-wrap items-center gap-2" data-testid="dash-toolbar">
        {access === 'none' ? (
          <>
            <span className="text-xs text-gray-400" role="note" data-testid="dash-viewer-note">{E.VIEWER_NOTE_TEXT}</span>
            <button type="button" className={BTN} data-testid="dash-export" onClick={openExport}>Export</button>
          </>
        ) : editing ? (
          <>
            <button type="button" className={BTN} data-testid="dash-add" onClick={() => setModal({ type: 'add' })}>+ Add widget</button>
            <button type="button" className={BTN} data-testid="dash-reset" disabled={!dirty} onClick={reset}>Reset</button>
            {canReset ? <button type="button" className={BTN} data-testid="dash-reset-original" disabled={busy} onClick={() => setModal({ type: 'reset-original' })}>Reset to original</button> : null}
            <button type="button" className={BTN} data-testid="dash-export" onClick={openExport}>Export</button>
            <button type="button" className={BTN} data-testid="dash-done" onClick={done}>Done</button>
            <button type="button" className={PRIMARY} data-testid="dash-save" disabled={!gate.allowed || busy} title={gate.reason} aria-describedby={gate.allowed ? undefined : 'dash-save-why'} onClick={save}>Save</button>
            {!gate.allowed && !dirty ? <span id="dash-save-why" className="text-xs text-gray-400" data-testid="dash-save-why">{gate.reason}</span> : null}
          </>
        ) : (
          <>
            <button type="button" className={PRIMARY} data-testid="dash-edit" disabled={busy} onClick={beginEdit}>Edit</button>
            <button type="button" className={BTN} data-testid="dash-add" disabled={busy} onClick={addWidget}>+ Add widget</button>
            {canReset ? <button type="button" className={BTN} data-testid="dash-reset-original" disabled={busy} onClick={() => setModal({ type: 'reset-original' })}>Reset to original</button> : null}
            <button type="button" className={BTN} data-testid="dash-export" onClick={openExport}>Export</button>
            <button type="button" className={BTN} data-testid="dash-import" onClick={() => setModal({ type: 'import' })}>Import</button>
            <button type="button" className={BTN} data-testid="dash-duplicate-btn" disabled={busy} title="Make another copy of this dashboard" onClick={() => duplicate()}>Duplicate</button>
            {!isDefault && !(ed.readOnly && !(list.data && list.data.default)) ? <button type="button" className={BTN} data-testid="dash-default" onClick={setDefault}>Set as default</button> : null}
            {!ed.readOnly ? <button type="button" className={BTN} data-testid="dash-delete" onClick={() => setModal({ type: 'delete' })}>Delete</button> : null}
          </>
        )}
      </div>
    </div>
  )

  return (
    <div data-testid="dashboard-view" data-page={page} data-state="ok" data-dashboard={ed.id} data-editing={editing ? 'yes' : 'no'} className={bare ? 'space-y-2' : 'space-y-3'}>
      {bare ? null : (
        <div className="flex flex-wrap items-center justify-between gap-2" data-testid="dash-header">
          {hideFilterBar ? <span /> : <FilterBar filter={eff} onChange={setFilter} windows={wins} scopeOptions={scopeOptions} />}
          <div className="flex items-center gap-2 text-xs font-mono text-gray-400">{toolbar}</div>
        </div>
      )}
      {bar}

      {notice ? (
        <Alert tone={notice.tone} title={notice.title} testid="dash-notice" onDismiss={() => setNotice(null)}
          action={notice.reload ? <button type="button" className={BTN} data-testid="dash-reload" onClick={reload}>Reload</button> : null}>
          {notice.errors && notice.errors.length ? <ul className="list-disc pl-4" data-testid="dash-notice-errors">{notice.errors.map((m, i) => <li key={i}>{m}</li>)}</ul> : null}
        </Alert>
      ) : null}
      {E.showsOriginalChanged(ed) ? (
        <Alert tone="info" title="The original changed" testid="dash-original-changed"
          action={<span className="flex flex-wrap gap-2">
            <button type="button" className={BTN} data-testid="dash-compare" onClick={() => setModal({ type: 'compare' })}>Compare</button>
            <button type="button" className={BTN} data-testid="dash-original-reset" disabled={!admin || busy} title={admin ? '' : E.ADMIN_ONLY_TEXT} onClick={() => setModal({ type: 'original-reset' })}>Reset to the new original</button>
            <button type="button" className={BTN} data-testid="dash-original-keep" disabled={!admin || busy} title={admin ? '' : E.ADMIN_ONLY_TEXT} onClick={keepMine}>Keep my version</button>
          </span>}>
          The curated dashboard this one was copied from has a newer version. Your copy is unchanged.
        </Alert>
      ) : null}
      {schemaQ.error ? <Alert tone="warn" testid="dash-schema-warn">Labels, units and the Add widget options could not be loaded ({schemaQ.error}).</Alert> : null}
      {orgNote}
      {bare || !body.guide ? null : <Guide answers={body.guide.answers} watch={body.guide.watch} healthy action={undefined} />}

      <Wrap range={eff.range} filter={eff}>
        <DashboardBody dashboard={view} filter={eff} schema={schema} panels={panels} overrides={overrides} fetcher={fetcher} pollMs={pollMs} onResult={onResult} onCsv={csv} edit={edit} />
      </Wrap>
      {bare ? null : <DashboardFooter items={body.footer} asOf={asOf} />}

      {modal && modal.type === 'add' ? <AddWidgetDrawer schema={schema} widgets={widgets} filter={eff} fetcher={fetcher} onClose={() => setModal(null)}
        onAdd={(spec) => { setEd(E.addWidget(ed, spec)); setModal(null); ok(`Added ${spec.title}. Save to keep it.`) }} /> : null}
      {modal && modal.type === 'unsaved' ? (
        <Modal title="Unsaved changes" testid="dash-unsaved-modal" onClose={() => setModal(null)}>
          <div className="px-5 py-4 text-sm text-gray-300 space-y-3">
            <p>You changed this dashboard. {gate.allowed ? 'Save the changes or discard them?' : `${gate.reason}. Discard the changes, or keep editing.`}</p>
            <div className="flex justify-end gap-2">
              <button type="button" className={BTN} data-testid="dash-keep" onClick={() => setModal(null)}>Keep editing</button>
              <button type="button" className={BTN} data-testid="dash-discard" onClick={() => { const n = modal.then; setEd(E.resetDraft(ed)); setModal(null); n && n() }}>Discard</button>
              <button type="button" className={PRIMARY} data-testid="dash-modal-save" disabled={!gate.allowed || busy} title={gate.reason} onClick={async () => { const n = modal.then; if (await save()) { setModal(null); n && n() } else setModal(null) }}>Save</button>
            </div>
          </div>
        </Modal>
      ) : null}
      {modal && modal.type === 'export' ? <ExportModal text={modal.text} note={modal.note} name={ed.draftName} onClose={() => setModal(null)} /> : null}
      {modal && modal.type === 'import' ? <ImportModal schema={schema} api={A} onClose={() => setModal(null)}
        onImported={(d) => { setModal(null); setEd(E.fromDashboard(d)); setPick(d.id); reloadList(); ok(`Imported "${d.name}" as a new dashboard.`) }} /> : null}
      {modal && modal.type === 'compare' ? <CompareModal curated={curatedQ} mine={ed} admin={admin} onClose={() => setModal(null)} onKeep={keepMine} /> : null}
      {modal && modal.type === 'original-reset' ? (
        <ConfirmDialog title="Reset to the new original?" confirmLabel="Reset to the new original" danger testid="dash-original-reset-confirm" onClose={() => setModal(null)}
          body="Your copy's widgets are replaced by the curated dashboard's current ones and this is saved at once. Your own layout changes in this copy are lost."
          onConfirm={adopt} />
      ) : null}
      {modal && modal.type === 'reset-original' ? (
        <ConfirmDialog title="Reset to original?" confirmLabel="Reset to original" danger testid="dash-reset-original-confirm" onClose={() => setModal(null)}
          body={E.RESET_ORIGINAL_BODY} onConfirm={adopt} />
      ) : null}
      {modal && modal.type === 'delete' ? (
        <ConfirmDialog title={`Delete ${ed.savedName}?`} confirmLabel="Delete" danger onClose={() => setModal(null)}
          body="The dashboard is removed for everyone in this workspace. The curated dashboard stays."
          onConfirm={async () => { unwrap(await A.deleteDashboard(ed.id)); setEd(null); setEditing(false); setPick(null); reloadList(); ok('Deleted the dashboard.') }} />
      ) : null}
    </div>
  )
}

function ExportModal({ text, note, name, onClose }) {
  const [copied, setCopied] = useState(false)
  return (
    <Modal title="Dashboard JSON" wide testid="dash-export-modal" onClose={onClose}>
      <div className="px-5 py-4 space-y-3">
        <p className="text-xs text-gray-400">{note}</p>
        <pre data-testid="dash-export-json" className="max-h-[50vh] overflow-auto rounded border border-white/15 bg-black/40 p-3 text-xs text-gray-200 font-mono">{text}</pre>
        <div className="flex justify-end gap-2">
          <button type="button" className={BTN} data-testid="dash-export-copy" onClick={() => { try { navigator.clipboard.writeText(text); setCopied(true) } catch { /* clipboard may be blocked */ } }}>{copied ? 'Copied' : 'Copy'}</button>
          <button type="button" className={BTN} data-testid="dash-export-download" onClick={() => API.downloadText(`${String(name || 'dashboard').toLowerCase().replace(/[^a-z0-9]+/g, '-')}.json`, text, 'application/json')}>Download</button>
          <button type="button" className={PRIMARY} onClick={onClose}>Close</button>
        </div>
      </div>
    </Modal>
  )
}

function ImportModal({ schema, api, onClose, onImported }) {
  const [text, setText] = useState('')
  const [errors, setErrors] = useState([])
  const [busy, setBusy] = useState(false)
  const run = async () => {
    setBusy(true); setErrors([])
    const r = await api.importDashboard(text, schema)
    setBusy(false)
    if (r.ok) return onImported(r.data)
    setErrors(r.error.errors && r.error.errors.length ? r.error.errors : [r.error.message])
  }
  const file = (e) => { const f = e.target.files && e.target.files[0]; if (f) f.text().then(setText) }
  return (
    <Modal title="Import dashboard JSON" wide testid="dash-import-modal" onClose={onClose}>
      <div className="px-5 py-4 space-y-3">
        <p className="text-xs text-gray-400">Paste a dashboard exported from this product. It is checked before anything is stored; a file with an unknown metric or an extra key is refused as a whole.</p>
        <input type="file" accept="application/json,.json" onChange={file} aria-label="Choose a JSON file" data-testid="dash-import-file" className="text-xs text-gray-300" />
        <textarea value={text} onChange={(e) => setText(e.target.value)} rows={10} spellCheck={false} aria-label="Dashboard JSON" data-testid="dash-import-text" className="w-full rounded border border-white/20 bg-black/40 p-2 text-xs font-mono text-gray-200" />
        {errors.length ? <Alert tone="error" title="Nothing was imported" testid="dash-import-errors"><ul className="list-disc pl-4">{errors.map((m, i) => <li key={i}>{m}</li>)}</ul></Alert> : null}
        <div className="flex justify-end gap-2">
          <button type="button" className={BTN} onClick={onClose}>Cancel</button>
          <button type="button" className={PRIMARY} disabled={!text.trim() || busy} data-testid="dash-import-go" onClick={run}>Import</button>
        </div>
      </div>
    </Modal>
  )
}

function CompareModal({ curated, mine, admin, onClose, onKeep }) {
  const d = curated ? E.diffWidgets(curated.spec, mine.saved) : null
  const row = (label, ids, tone) => <li key={label} className="flex gap-2"><span className={`w-24 shrink-0 ${tone}`}>{label}</span><span className="text-gray-200">{ids.length ? ids.join(', ') : 'none'}</span></li>
  return (
    <Modal title="Compare with the original" testid="dash-compare-modal" onClose={onClose}>
      <div className="px-5 py-4 space-y-3 text-sm">
        {!d ? <p className="text-gray-400">Loading the curated dashboard…</p> : (
          <>
            <p className="text-gray-300">Widgets of the curated dashboard (version {curated.version}) against your copy.</p>
            <ul className="space-y-1 font-mono text-xs" data-testid="dash-compare-list">
              {row('Only in the original', d.removed, 'text-cyan-300')}
              {row('Only in my copy', d.added, 'text-emerald-300')}
              {row('Changed in my copy', d.changed, 'text-amber-300')}
            </ul>
          </>
        )}
        <div className="flex justify-end gap-2">
          <button type="button" className={BTN} onClick={onKeep} disabled={!admin} title={admin ? '' : E.ADMIN_ONLY_TEXT} data-testid="dash-compare-keep">Keep my version</button>
          <button type="button" className={PRIMARY} onClick={onClose}>Close</button>
        </div>
      </div>
    </Modal>
  )
}
