import React from 'react'
import { AdoptersTable, ModePicker } from '../../Setup'
import { BTN, BTN2 } from './ui'

// The two administrator steps that open the first-run wizard (after `aq quickstart` has done the work, these confirm it): the
// mode and the adopters. Controlled, like the other steps; both are skippable, and the wizard's Back / Next move on without them.

function Actions({ onConfirm, onSkip, confirmLabel, id }) {
  return (
    <div className="flex flex-wrap gap-3">
      <button type="button" className={BTN} onClick={onConfirm} data-testid={`first-agent-${id}-confirm`}>{confirmLabel}</button>
      <button type="button" className={BTN2} onClick={onSkip} data-testid={`first-agent-${id}-skip`}>Skip this step</button>
    </div>
  )
}

function Mode({ view, draft, onDraft, onSave, busy, error, saved, onConfirm, onSkip }) {
  return (
    <div className="space-y-3" data-testid="first-agent-mode">
      <ModePicker view={view} draft={draft} onDraft={onDraft} onSave={onSave} busy={busy} error={error} saved={saved} id="first-agent-mode-select" />
      <Actions id="mode" confirmLabel="This is right" onConfirm={onConfirm} onSkip={onSkip} />
    </div>
  )
}

function Adopters({ data, mode, onMode, onConfirm, onSkip }) {
  return (
    <div className="space-y-3" data-testid="first-agent-adopters">
      <AdoptersTable data={data} mode={mode} onMode={onMode} id="first-agent-adopter-mode" />
      <Actions id="adopters" confirmLabel="Done" onConfirm={onConfirm} onSkip={onSkip} />
    </div>
  )
}

export default { Mode, Adopters }
