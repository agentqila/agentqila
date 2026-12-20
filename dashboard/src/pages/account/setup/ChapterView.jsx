import React, { useState } from 'react'
import { apiFetch, isScopeChange } from '../../../api'
import { accountApi } from '../../../workspaceApi'
import { validateFields } from '../../../ds/forms'
import { saveInstanceSetting } from '../../../ds/instanceSettings'
import Alert from '../../../components/ds/Alert'
import { BTN } from '../../workspace/panels'
import SettingRow, { initialDraft } from './SettingRow'
import { FIELDS } from '../AccountSettings'
import { LinkRow, OrgRow, PanelRow, orgField, orgWire, refArg, refKind } from './refs'

// One chapter of the settings story: its essential items, the rest under "More in this step", Back and "Save and continue".
// Save sends only changed values (registry settings one by one, organization fields in one request) and moves on when all
// succeed. A refusal stays in the chapter next to its field; a database that cannot be written disables the registry rows.

const GHOST = 'px-3 py-1.5 rounded border border-white/10 text-gray-300 text-xs font-mono hover:bg-white/5'

/** PUT one registry setting through the shared helper; returns { error, status }. */
async function putSetting(name, value) {
  let status = 0
  const fetchFn = (p, o) => apiFetch(p, o).then(r => { status = r.status; return r })
  const r = await saveInstanceSetting(fetchFn, name, value)
  return { error: r.error, status }
}

export default function ChapterView({ chapter, story, org, orgError = '', onSaved, onNext, onBack, initialBlocked = '' }) {
  const [drafts, setDrafts] = useState({})     // setting name -> text
  const [orgDrafts, setOrgDrafts] = useState({})
  const [errors, setErrors] = useState({})      // setting name or org field -> message
  const [blocked, setBlocked] = useState(initialBlocked)
  const [saved, setSaved] = useState({})
  const [busy, setBusy] = useState(false)
  const items = chapter.items || []
  const index = story.chapters.findIndex(c => c.id === chapter.id)
  const hasOrg = items.some(i => refKind(i.ref) === 'org')
  const hasSettings = items.some(i => refKind(i.ref) === 'setting' && i.setting && !i.setting.locked && !i.setting.managed_at)

  const note = (name, res) => {
    if (res.status === 503) { setBlocked(res.error); return }
    setErrors(e => ({ ...e, [name]: res.error }))
  }
  const confirm = async (name, value) => {
    setBusy(true)
    const res = await putSetting(name, value)
    setBusy(false)
    if (res.error) note(name, res)
    else { setSaved(s => ({ ...s, [name]: true })); onSaved() }
  }

  const changedSettings = () => items.filter(i => refKind(i.ref) === 'setting' && i.setting && drafts[i.setting.name] !== undefined)
    .map(i => i.setting).filter(s => !s.locked && !s.managed_at && drafts[s.name] !== initialDraft(s) && (s.kind !== 'secret_url' || String(drafts[s.name]).trim()))

  const save = async () => {
    setBusy(true)
    const errs = {}
    let ok = true
    if (!blocked) {
      for (const s of changedSettings()) {
        const res = await putSetting(s.name, String(drafts[s.name]).trim())
        if (res.error) { ok = false; if (res.status === 503) { setBlocked(res.error); break } errs[s.name] = res.error }
      }
    } else if (changedSettings().length) ok = false
    const fields = items.filter(i => refKind(i.ref) === 'org').map(i => orgField(i.ref)).filter(Boolean)
    const changes = {}
    for (const f of fields) {
      if (orgDrafts[f.name] === undefined || !org) continue
      const v = orgWire(f, orgDrafts[f.name])
      if (v !== org[f.name]) changes[f.name] = v
    }
    if (Object.keys(changes).length) {
      const all = Object.fromEntries(FIELDS.map(f => [f.name, orgDrafts[f.name] !== undefined ? orgDrafts[f.name] : org[f.name]]))
      const bad = validateFields(fields, all)
      if (Object.keys(bad).length) { Object.assign(errs, bad); ok = false } else {
        try { await accountApi.putSettings(changes) } catch (e) { if (!isScopeChange(e)) { errs._org = e.message; ok = false } }
      }
    }
    setErrors(errs)
    setBusy(false)
    onSaved()
    if (ok) { setDrafts({}); setOrgDrafts({}); onNext() }
  }

  const row = it => {
    const k = refKind(it.ref)
    if (k === 'setting' && it.setting) {
      const n = it.setting.name
      return <SettingRow key={it.ref} item={it} draft={drafts[n]} onDraft={v => setDrafts(d => ({ ...d, [n]: v }))} saved={saved[n]}
        onSave={v => confirm(n, v)} error={errors[n]} disabledReason={blocked ? 'Cannot be changed now: the settings store is read only.' : ''} />
    }
    if (k === 'org') return <OrgRow key={it.ref} item={it} org={org} disabledReason={org ? '' : (orgError ? 'Not editable now: the organization settings could not be loaded.' : 'Loading the organization settings…')} drafts={orgDrafts} onDraft={(f, v) => setOrgDrafts(d => ({ ...d, [f]: v }))} error={errors[refArg(it.ref)]} />
    if (k === 'panel') return <PanelRow key={it.ref} item={it} />
    if (k === 'link') return <LinkRow key={it.ref} item={it} />
    return null
  }
  const essentials = items.filter(i => i.essential)
  const more = items.filter(i => !i.essential)
  const saveDisabled = busy || (!!blocked && !hasOrg)
  const last = index === story.chapters.length - 1

  return (
    <section className="rounded-lg border border-white/10 p-5 space-y-4" data-testid="setup-chapter" data-chapter={chapter.id}>
      <header className="flex items-baseline justify-between gap-4">
        <h2 className="text-base font-semibold text-gray-100">{`${index + 1}. ${chapter.title}`}</h2>
        <span className="text-xs text-gray-500">{`Step ${index + 1} of ${story.chapters.length}`}</span>
      </header>
      {chapter.intro && <p className="text-sm text-gray-400 -mt-2">{chapter.intro}</p>}
      {blocked && (
        <Alert tone="warn" testid="chapter-blocked" title="Settings cannot be saved right now">
          {blocked}{hasOrg ? ' The organization fields can still be saved.' : ''}
        </Alert>
      )}
      {errors._org && <Alert>{errors._org}</Alert>}
      {essentials.length > 0 && <div>{essentials.map(row)}</div>}
      {more.length > 0 && (
        <details className="group rounded border border-white/5 px-3" open={essentials.length === 0 && !chapter.collapsed ? true : undefined}>
          <summary className="cursor-pointer select-none py-2 text-xs text-gray-400 hover:text-gray-200">More in this step ({more.length})</summary>
          <div className="pb-2">{more.map(row)}</div>
        </details>
      )}
      <footer className="flex items-center justify-end gap-2 pt-2">
        {index > 0 && <button type="button" className={GHOST} onClick={onBack}>Back</button>}
        <button type="button" className={BTN} disabled={saveDisabled} onClick={save}
          title={saveDisabled && blocked ? 'Nothing here can be saved while the settings store is read only' : undefined}>
          {last ? 'Save and review' : 'Save and continue'}
        </button>
      </footer>
    </section>
  )
}

