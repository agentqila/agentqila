import React, { useCallback, useEffect, useState } from 'react'
import { accountApi } from '../../workspaceApi'
import { useStore } from '../../store'
import { Pill } from './Wf'
import ConfirmDialog from './ConfirmDialog'
import { BANNER_TEXT, CONFIRM, SAMPLE_BADGE, cardState, createsList, failureWords, forceable, sampleIds } from '../../ds/sampleOrg'

const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-300 rounded'
const BTN = `px-3 py-1.5 rounded bg-cyan-500/10 text-cyan-300 text-xs font-semibold hover:bg-cyan-500/20 disabled:opacity-50 ${FOCUS}`
const BTN2 = `px-2.5 py-1 rounded border border-white/10 text-gray-300 text-xs hover:bg-white/5 disabled:opacity-50 ${FOCUS}`

// One shared status for the card, the banner and the row badges: read once, refreshed after a load or a removal.
let current = { loading: true, data: null, error: '' }
let started = false
const listeners = new Set()
const publish = (s) => { current = s; listeners.forEach(l => l(s)) }

/** Re-read GET /api/account/sample-org. A refusal (not an administrator, workspaces off) is "no sample UI", not an error. */
export async function refreshSampleOrg() {
  try {
    publish({ loading: false, data: await accountApi.sampleOrg(), error: '', hidden: false })
  } catch (e) {
    const hidden = e && (e.status === 401 || e.status === 403 || e.status === 404)
    publish({ loading: false, data: null, error: hidden ? '' : ((e && e.message) || 'unavailable'), hidden: !!hidden })
  }
}

/** The shared sample-organization status: `{loading, data, error, hidden}`; `hidden` = this viewer or install has no sample feature. */
export function useSampleOrg() {
  const [s, setS] = useState(current)
  const user = useStore(st => st.user)
  useEffect(() => { listeners.add(setS); setS(current); return () => { listeners.delete(setS) } }, [])
  useEffect(() => { if (user && !started) { started = true; refreshSampleOrg() } }, [user])
  return s
}

/** The small "Sample" badge for a row whose id the sample owns (`kind`: departments | workspaces | principals). */
export function SampleBadge({ id, kind }) {
  const s = useSampleOrg()
  if (!s.data || !s.data.present || !sampleIds(s.data)[kind].has(id)) return null
  return <span data-testid="sample-badge" title="This is sample data (Acme Corp, made up). Remove it from Get started." className="shrink-0"><Pill tone="warn">{SAMPLE_BADGE}</Pill></span>
}

/** Load / Remove with a confirm dialog and a force path when the server says force can override. */
function useSampleActions(onChanged) {
  const [dialog, setDialog] = useState(null)  // 'load' | 'remove' | 'force'
  const [why, setWhy] = useState('')
  const reloadWorkspaces = useStore(st => st.reloadWorkspaces)
  const done = async (out) => {
    await refreshSampleOrg()
    try { reloadWorkspaces && reloadWorkspaces() } catch { /* the switcher refreshes on its own too */ }
    onChanged && onChanged(out)
    return out
  }
  const run = async (kind) => {
    try {
      const out = kind === 'remove' ? await accountApi.removeSampleOrg() : await accountApi.loadSampleOrg(kind === 'force')
      await done(out)
    } catch (e) {
      if (kind === 'load' && forceable(e)) { setWhy(failureWords(e)); setDialog('force'); throw new Error('__retry_with_force__') }
      throw new Error(failureWords(e))
    }
  }
  const dlg = !dialog ? null : dialog === 'force' ? (
    <ConfirmDialog title="This install already has data" confirmLabel="Load next to it" danger onClose={() => setDialog(null)} onConfirm={() => run('force')}
      body={<p>{why} Your own rows are never changed or merged; the sample goes in its own departments and workspaces.</p>} />
  ) : (
    <ConfirmDialog title={CONFIRM[dialog].title} confirmLabel={CONFIRM[dialog].confirm} danger={dialog === 'remove'} onClose={() => setDialog(prev => (prev === 'force' ? 'force' : null))}
      onConfirm={async () => { try { await run(dialog) } catch (e) { if (e.message === '__retry_with_force__') return; throw e } }}
      body={<p>{CONFIRM[dialog].body}</p>} />
  )
  return { open: setDialog, dialog: dlg }
}

/** The card (presentational): what loading creates, what is blocking it, Load / Remove. `compact` is the empty-state variant. */
export function SampleOrgCardView({ status, onLoad, onRemove, compact = false, optional = false }) {
  const st = cardState(status)
  const list = createsList(status && status.data && status.data.creates)
  return (
    <section className="glass-card p-4 space-y-2" aria-labelledby="sample-org-h" data-testid="sample-org-card">
      <h2 id="sample-org-h" className="text-sm font-bold text-white">
        {st.kind === 'present' ? 'Sample organization is loaded' : 'Load a sample organization'}{' '}
        {optional ? <Pill tone="plain">Optional</Pill> : null}
      </h2>
      {st.kind === 'loading' ? <p className="cc-text-meta text-gray-400" role="status" data-testid="sample-loading">Checking the sample organization.</p> : null}
      {st.kind === 'error' ? <p className="cc-text-meta text-amber-300" role="alert" data-testid="sample-error">The sample organization could not be checked ({st.words}). Nothing was changed; try again in a moment.</p> : null}
      {st.kind === 'present' ? <p className="cc-text-meta text-gray-300" data-testid="sample-present">Acme Corp (sample) is in this install: departments, workspaces, people, runs, costs and budgets, all labelled Sample. Open Overview, Runs, Cost or View as to see them. Remove it any time; your own data is not touched.</p> : null}
      {st.kind === 'absent' || st.kind === 'blocked' ? (
        <>
          <p className="cc-text-meta text-gray-400">{compact ? 'See how Organization, Department and Workspace fit together with a made-up company. ' : 'The levels (Organization, Department, Workspace) are easier to understand with something in them. This adds a made-up company; it creates:'}</p>
          {compact ? null : <ul className="cc-text-meta text-gray-300 list-disc pl-5 space-y-0.5" data-testid="sample-creates">{list.map(t => <li key={t}>{t}</li>)}</ul>}
          <p className="cc-text-meta text-gray-400">Everything is labelled Sample and is never mixed into your own data. You can remove it any time.</p>
          {st.kind === 'absent' && st.note ? <p className="cc-text-meta text-amber-300" data-testid="sample-blend">{st.note}</p> : null}
          {st.kind === 'blocked' ? <p className="cc-text-meta text-amber-300" role="status" data-testid="sample-blocked">{st.words}</p> : null}
        </>
      ) : null}
      <div className="flex flex-wrap items-center gap-2 pt-1">
        {st.kind === 'absent' || st.kind === 'blocked' ? <button type="button" className={BTN} onClick={onLoad} disabled={st.kind === 'blocked' && !st.forceable} data-testid="sample-load">Load sample data</button> : null}
        {st.kind === 'present' ? <button type="button" className={BTN2} onClick={onRemove} data-testid="sample-remove">Remove sample data</button> : null}
      </div>
    </section>
  )
}

/** The connected card for Get started and the empty states: null where the viewer or the install has no sample feature. */
export default function SampleOrgCard({ compact = false, optional = false, onChanged }) {
  const status = useSampleOrg()
  const a = useSampleActions(onChanged)
  const refresh = useCallback(() => refreshSampleOrg(), [])
  useEffect(() => { if (!status.loading) refresh() }, [])  // eslint-disable-line react-hooks/exhaustive-deps
  if (status.hidden) return null
  return <>
    <SampleOrgCardView status={status} onLoad={() => a.open('load')} onRemove={() => a.open('remove')} compact={compact} optional={optional} />
    {a.dialog}
  </>
}

/** The one-line banner on pages while the sample is present: "Showing sample data (Acme Corp, made up). Remove". */
export function SampleBannerView({ present, onRemove }) {
  if (!present) return null
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-1 text-xs border-b border-amber-400/30 bg-amber-500/10 text-amber-100" role="status" data-testid="sample-banner">
      <span><Pill tone="warn">{SAMPLE_BADGE}</Pill> <span className="ml-1">{BANNER_TEXT}</span></span>
      <button type="button" onClick={onRemove} data-testid="sample-banner-remove" className={`px-2 py-0.5 rounded border border-amber-300/50 hover:bg-amber-400/20 ${FOCUS}`}>Remove</button>
    </div>
  )
}

/** Mounted once in the shell: shown to administrators while the sample is loaded. */
export function SampleBanner() {
  const status = useSampleOrg()
  const a = useSampleActions()
  return <>
    <SampleBannerView present={!!(status.data && status.data.present)} onRemove={() => a.open('remove')} />
    {a.dialog}
  </>
}
