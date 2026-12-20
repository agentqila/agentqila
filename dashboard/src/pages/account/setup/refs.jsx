import React from 'react'
import { Link } from 'react-router-dom'
import { FIELDS, OrgFieldControl } from '../AccountSettings'
import OrgNameField from '../../../components/ds/OrgNameField'
import DelegationsPanel from '../../../components/ds/DelegationsPanel'
import { delegationApi } from '../../../workspaceApi'

// The story items that are not registry settings: an organization field (org:<field>), an existing panel (panel:<id>) or a link
// (link:<path>). Registry settings (setting:<name>) are SettingRow's.

export const refKind = ref => String(ref).split(':', 1)[0]
export const refArg = ref => String(ref).slice(String(ref).indexOf(':') + 1)
export const orgField = ref => FIELDS.find(f => f.name === refArg(ref))

/** The wire value of an org field draft (numbers as numbers, text trimmed). */
export function orgWire(f, v) {
  if (f.type === 'number') return Number(v)
  if (f.type === 'text') return String(v ?? '').trim()
  return v
}

function Frame({ item, children, testid }) {
  return (
    <div className="py-3 border-t border-white/5 first:border-t-0 grid gap-1.5 sm:grid-cols-[minmax(12rem,18rem)_1fr]" data-testid={testid} data-ref={item.ref}>
      <div>
        <div className="text-sm text-gray-100">{item.plain}</div>
        {item.why && <div className="text-xs text-gray-500 mt-0.5">{item.why}</div>}
      </div>
      <div className="space-y-1.5">{children}</div>
    </div>
  )
}

/** One org field: value from the drafts (or the org settings), onDraft(name, value). */
export function OrgRow({ item, org, drafts, onDraft, error, disabledReason = '' }) {
  const f = orgField(item.ref)
  if (!f) return null
  const value = drafts[f.name] !== undefined ? drafts[f.name] : (org ? org[f.name] ?? '' : '')
  return (
    <Frame item={item} testid="org-row">
      <div className="max-w-md"><OrgFieldControl f={f} id={`st-${f.name}`} value={value} disabled={!org} onChange={v => onDraft(f.name, v)} /></div>
      {!org && disabledReason && <div className="cc-text-meta text-gray-500" data-testid="org-row-disabled">{disabledReason}</div>}
      {error && <div className="cc-text-meta text-red-300" role="alert">{error}</div>}
    </Frame>
  )
}

export function PanelRow({ item }) {
  const id = refArg(item.ref)
  return (
    <Frame item={item} testid="panel-row">
      {id === 'org-name' ? <OrgNameField bare />
        : id === 'auditors' ? <DelegationsPanel title="Auditors" testid="org-auditors" scopeKind="org" scopeId="org_default" list={delegationApi.org} base="/api/account/delegations" />
          : null}
    </Frame>
  )
}

export function LinkRow({ item }) {
  return (
    <Frame item={item} testid="link-row">
      <Link to={refArg(item.ref)} className="text-sm text-cyan-300 hover:underline">Open</Link>
    </Frame>
  )
}
