import React, { useEffect, useState } from 'react'
import { askConfirm } from '../ds/askConfirm'
import { arr, errText, fetchJson, sendJson, postJson } from '../../runsShared'
import { CHANNEL_KINDS, WEBHOOK_FORMATS, channelDraft, channelBody } from '../../ruleBuilder'
import {
  filterChannels, filterChoices, kindChoices, scopeBody, scopeChip, scopeDraft, scopeProblem, targetChoices,
} from '../../ds/scopeLadders'
import Alert from '../ds/Alert'
import EmptyState from '../ds/EmptyState'

const field = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 disabled:opacity-50'
const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'
const CHIP_TONE = { ok: 'border-emerald-400/40 text-emerald-300', info: 'border-sky-400/40 text-sky-300', plain: 'border-white/15 text-gray-300' }

/* Notification channels rules can name in `notify`. A channel has a scope (the organization, a department or a workspace): an
   alert for a workspace goes to the channels of that workspace, then of its department, then of the organization (the server
   decides; a plain organization channel still receives it, an organization channel marked "fallback only" only when no
   workspace or department channel did). Webhook URLs are only ever shown masked: an edit with an empty URL keeps the stored one. */
export default function ChannelsTab() {
  const [state, setState] = useState({ data: null, error: null, loading: true })
  const [draft, setDraft] = useState(null)
  const [msg, setMsg] = useState({ text: '', error: false })
  const [tick, setTick] = useState(0)
  const [kindFilter, setKindFilter] = useState('')
  useEffect(() => {
    let dead = false
    fetchJson('/api/rules/channels').then((d) => { if (!dead) setState({ data: d, error: null, loading: false }) }).catch((e) => { if (!dead) setState((c) => ({ data: c.data, error: errText(e), loading: false })) })
    return () => { dead = true }
  }, [tick])
  const options = state.data ? state.data.scope_options : null
  const readOnly = !state.data || !!state.data.read_only
  // the server says what this viewer may change (Rust scope_allowed): per channel `can_edit` / `can_test`, and `can_create`
  const canCreate = !readOnly && state.data.can_create !== false
  const denied = !!state.error && /forbidden|not allowed|cannot|403/i.test(state.error) && !state.data
  const say = (text, error = false) => setMsg({ text, error })
  const save = () => {
    const problem = scopeProblem(draft)
    if (problem) { say(problem, true); return }
    postJson('/api/rules/channels', { ...channelBody(draft), ...scopeBody(draft) })
      .then(() => { say(`Saved channel ${draft.id}.`); setDraft(null); setTick((t) => t + 1) }).catch((e) => say(errText(e), true))
  }
  const remove = async (id) => {
    if (!(await askConfirm({ title: `Delete channel ${id}`, body: 'Rules that notify this channel will record "skipped: unknown channel" from now on.', confirmLabel: 'Delete channel', danger: true }))) return
    sendJson(`/api/rules/channels/${encodeURIComponent(id)}`, 'DELETE').then(() => { say(`Deleted ${id}.`); setTick((t) => t + 1) }).catch((e) => say(errText(e), true))
  }
  const test = (id) => {
    say(`Sending a test message on ${id}…`)
    postJson(`/api/rules/channels/${encodeURIComponent(id)}/test`, {}).then((r) => say(`Test on ${id}: ${r.outcome}`, r.outcome !== 'done')).catch((e) => say(errText(e), true))
  }
  const all = arr(state.data && state.data.channels)
  const shown = filterChannels(all, kindFilter)
  const kinds = kindChoices(options)
  const targets = draft ? targetChoices(options, draft.scope_kind) : []
  const setKind = (k) => setDraft({ ...draft, scope_kind: k, scope_id: k === 'org' ? '' : (targetChoices(options, k)[0] || { value: '' }).value, fallback_only: k === 'org' ? draft.fallback_only : false })
  return (
    <div className="glass-card p-3 text-xs font-mono space-y-2" data-testid="channels-tab" aria-busy={state.loading}>
      {msg.text ? <div data-testid="channels-message" role={msg.error ? 'alert' : 'status'} className={msg.error ? 'text-red-400' : 'text-cyan-300'}>{msg.text}</div> : null}
      {denied ? <Alert tone="warn" testid="channels-denied">You do not have access to alert channels. Ask an administrator of your department or workspace, or an organization admin.</Alert> : null}
      {state.error && !denied ? <Alert tone="error" testid="channels-error">Could not load: {state.error}</Alert> : null}
      {state.loading && !state.data ? <p className="text-gray-500" role="status">Loading channels…</p> : null}
      {all.length > 0 ? (
        <label className="flex items-center gap-2 text-gray-400">
          <span>Scope</span>
          <select aria-label="Filter channels by scope" data-testid="channels-filter" className={field} value={kindFilter} onChange={(e) => setKindFilter(e.target.value)}>
            {filterChoices(all).map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
          </select>
        </label>
      ) : null}
      {state.data && all.length === 0 ? <EmptyState testid="channels-empty" title="No channels yet" body="A rule's notify action names a channel. Add one to receive its alerts." /> : null}
      {state.data && all.length > 0 && shown.length === 0 ? <p className="text-gray-500" data-testid="channels-filter-empty">No channel has that scope.</p> : null}
      {shown.map((c) => {
        const chip = scopeChip(c, options)
        return (
          <div key={c.id} data-testid={`channel-row-${c.id}`} className="flex flex-wrap gap-2 items-center border-b border-white/5 py-1">
            <span className="text-white">{c.id}</span><span className="text-gray-400">{c.kind}</span>
            <span data-testid={`channel-scope-${c.id}`} className={`rounded border px-1.5 py-0.5 ${CHIP_TONE[chip.tone] || CHIP_TONE.plain}`}>{chip.text}</span>
            {c.route && c.route !== c.id ? <span className="text-gray-500">receives “{c.route}”</span> : null}
            {c.kind === 'webhook' ? <span className="text-gray-500">{c.config.url} · {c.config.format}</span> : null}
            <span className="text-gray-600">{c.source}</span>
            {readOnly ? null : !c.can_test && !c.can_edit ? <span className="text-gray-600" data-testid={`channel-locked-${c.id}`}>Managed at its scope</span> : (
              <>
                {c.kind === 'statusline' || !c.can_test ? null : <button type="button" data-testid={`channel-test-${c.id}`} className={btn} onClick={() => test(c.id)}>Send test</button>}
                {c.can_edit ? <button type="button" className={btn} onClick={() => setDraft({ ...channelDraft(c), ...scopeDraft(c, options) })}>Edit</button> : null}
                {c.can_edit && c.source === 'db' ? <button type="button" className={btn} onClick={() => remove(c.id)}>Delete</button> : null}
              </>
            )}
          </div>
        )
      })}
      {!canCreate ? (state.data && !readOnly ? <p className="text-gray-500" data-testid="channels-no-create">You can view these channels but not add one.</p> : null) : draft ? (
        <div className="flex flex-wrap gap-2 items-center" role="group" aria-label="Channel">
          <input aria-label="channel id" className={`${field} w-32`} value={draft.id} disabled={!draft.isNew} onChange={(e) => setDraft({ ...draft, id: e.target.value })} />
          <select aria-label="channel kind" className={field} value={draft.kind} onChange={(e) => setDraft({ ...draft, kind: e.target.value })}>{CHANNEL_KINDS.map((k) => <option key={k} value={k}>{k}</option>)}</select>
          {kinds.length > 0 ? (
            <>
              <select aria-label="channel scope" data-testid="channel-scope-kind" className={field} value={draft.scope_kind} onChange={(e) => setKind(e.target.value)}>
                {kinds.map((k) => <option key={k.value} value={k.value}>{k.label}</option>)}
              </select>
              {draft.scope_kind !== 'org' ? (
                <select aria-label={`channel ${draft.scope_kind}`} data-testid="channel-scope-target" className={field} value={draft.scope_id} onChange={(e) => setDraft({ ...draft, scope_id: e.target.value })}>
                  {targets.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
                </select>
              ) : (
                <label className="flex items-center gap-1 text-gray-400" title="An organization channel marked fallback only receives an alert only when no workspace or department channel did.">
                  <input type="checkbox" data-testid="channel-fallback" checked={!!draft.fallback_only} onChange={(e) => setDraft({ ...draft, fallback_only: e.target.checked })} /> fallback only
                </label>
              )}
            </>
          ) : <span className="text-gray-500" data-testid="channel-scope-none">You cannot change the scope of a channel.</span>}
          <input aria-label="receives notifications named" className={`${field} w-32`} value={draft.route} placeholder={draft.id || 'name a rule uses'} onChange={(e) => setDraft({ ...draft, route: e.target.value })} />
          {draft.kind === 'webhook' ? (
            <>
              <input aria-label="webhook url" className={`${field} w-80`} type="password" autoComplete="off" value={draft.url} placeholder={draft.maskedUrl ? `${draft.maskedUrl} (empty = keep)` : 'https://…'} onChange={(e) => setDraft({ ...draft, url: e.target.value })} />
              <select aria-label="webhook format" className={field} value={draft.format} onChange={(e) => setDraft({ ...draft, format: e.target.value })}>{WEBHOOK_FORMATS.map((f) => <option key={f} value={f}>{f}</option>)}</select>
            </>
          ) : null}
          <button type="button" className={btn} onClick={save}>Save channel</button>
          <button type="button" className={btn} onClick={() => setDraft(null)}>Cancel</button>
        </div>
      ) : <button type="button" className={btn} onClick={() => setDraft({ ...channelDraft(null), ...scopeDraft(null, options) })}>New channel</button>}
    </div>
  )
}
