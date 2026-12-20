import React, { useEffect, useState } from 'react'
import { orgTreeApi } from '../../workspaceApi'
import { useStore } from '../../store'
import Alert from './Alert'
import { ORG_DEFAULT_LABEL, orgNameProblem, orgNamed } from '../../ds/orgTree'

// The organization's name on the Setup page (Account > Settings). The same endpoint and rule as the rename on the Organization tree
// (PUT /api/account/org-name: org admins, shared installs, Rust-validated, audited as org.rename). On a single-user install there is
// no organization to rename, so the field is read-only with a one-line note. `ctx` is given by tests; the page reads the store.
// `bare`: inside the Setup story, where the row already has the title and the reason; drops the box and the visible label (kept for screen readers).
export default function OrgNameField({ ctx: given, bare = false }) {
  const stored = useStore(s => s.catalogContext)
  const setCtx = useStore(s => s.setCatalogContext)
  const ctx = given || stored
  const shared = !!ctx && ctx.mode === 'shared'
  const current = ctx && ctx.org_name
  const [value, setValue] = useState(orgNamed(current) ? String(current).trim() : '')
  const [fail, setFail] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => { setValue(orgNamed(current) ? String(current).trim() : '') }, [current])
  if (!ctx) return <div className="text-xs text-cyan-400 font-mono animate-pulse" data-testid="org-name-loading">Loading…</div>
  const problem = orgNameProblem(value)
  const save = async (e) => {
    e.preventDefault()
    if (problem) { setFail(problem); return }
    setBusy(true); setFail(''); setMsg('')
    try {
      const out = await orgTreeApi.rename(value.trim())
      if (setCtx) setCtx({ ...ctx, org_name: out.name })
      setMsg('Saved')
    } catch (err) { setFail(err.message || 'The name could not be saved.') } finally { setBusy(false) }
  }
  return (
    <form onSubmit={save} className={bare ? 'space-y-2' : 'max-w-2xl space-y-2 rounded-lg border border-white/5 p-4'} data-testid="org-name-field" noValidate>
      <div className={bare ? '' : 'grid grid-cols-[14rem_1fr] gap-3 items-start'}>
        <label htmlFor="os-org-name" className={bare ? 'sr-only' : 'text-xs text-gray-400 pt-1.5'}>Organization name</label>
        <div>
          <input id="os-org-name" value={shared ? value : (orgNamed(current) ? String(current).trim() : ORG_DEFAULT_LABEL)} readOnly={!shared} disabled={!shared} maxLength={120}
            aria-invalid={shared && !!problem && value !== ''} onChange={e => { setValue(e.target.value); setFail(''); setMsg('') }} data-testid="org-name-setting"
            placeholder={shared ? ORG_DEFAULT_LABEL : undefined}
            className="w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40 disabled:opacity-60" />
          <div className="mt-1 cc-text-label text-gray-600" data-testid="org-name-note">
            {shared
              ? 'Shown in place of “Your organization” in the tree, breadcrumbs and the View as chooser. 1 to 80 characters. Each change is recorded in the audit log (org.rename).'
              : 'A single-user install has no organization name to set; it is set on a shared install.'}
          </div>
          {shared && value !== '' && problem && <div className="mt-1 cc-text-label text-red-300" data-testid="org-name-problem">{problem}</div>}
        </div>
      </div>
      {fail && <Alert tone="error" testid="org-name-fail">{fail}</Alert>}
      {shared && (
        <div className="flex items-center gap-3">
          <button type="submit" disabled={busy || !!problem} data-testid="org-name-save-setting"
            className="rounded border border-cyan-400/40 px-3 py-1 text-sm text-cyan-300 disabled:opacity-40">Save name</button>
          {msg && <span className="text-xs text-emerald-300" role="status">{msg}</span>}
        </div>
      )}
    </form>
  )
}
