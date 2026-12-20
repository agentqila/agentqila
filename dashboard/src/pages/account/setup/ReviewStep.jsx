import React from 'react'
import { reviewList, isSecret } from '../../../ds/settingsStory'
import { BTN } from '../../workspace/panels'

// The last step of the settings story: every value changed here, in story order, with the ones waiting on a restart flagged.
// A secret shows only "set" / "not set", never its value.

const GHOST = 'px-3 py-1.5 rounded border border-white/10 text-gray-300 text-xs font-mono hover:bg-white/5'

function itemFor(story, row) {
  const ch = story.chapters.find(c => c.id === row.chapterId)
  return (ch && ch.items.find(i => i.ref === row.ref && i.setting)) || null
}

function shown(s, value, labels = {}) {
  if (isSecret(s)) return s.has_value ? 'set' : 'not set'
  const v = String(value ?? '')
  return v === '' ? 'empty' : (labels[v] ?? v)
}

export default function ReviewStep({ story, onBack, onDone }) {
  const rows = reviewList(story)
  const restarts = rows.filter(r => r.restart).length
  return (
    <section className="rounded-lg border border-white/10 p-5 space-y-4" data-testid="setup-review">
      <header className="flex items-baseline justify-between gap-4">
        <h2 className="text-base font-semibold text-gray-100">Review</h2>
        <span className="text-xs text-gray-500">Last step</span>
      </header>
      <p className="text-sm text-gray-400 -mt-2">
        {rows.length ? 'Everything changed from its default here, in the order of the steps.' : 'Nothing has been changed from its default yet.'}
        {restarts ? ` ${restarts} of them take${restarts === 1 ? 's' : ''} effect after a restart.` : ''}
      </p>
      {rows.length > 0 && (
        <ul className="divide-y divide-white/5 rounded border border-white/5">
          {rows.map(r => (
            <li key={`${r.chapterId}:${r.ref}`} className="flex flex-wrap items-baseline gap-x-4 gap-y-1 px-3 py-2" data-testid="review-row">
              <span className="cc-text-meta text-gray-500 w-40 shrink-0">{r.title}</span>
              <span className="text-sm text-gray-100 flex-1 min-w-[12rem]">{r.plain}</span>
              <span className="text-sm font-mono text-gray-300">{(it => shown(it && it.setting, r.value, it && it.option_labels))(itemFor(story, r))}</span>
              {r.restart && <span className="cc-text-meta text-amber-300 w-full sm:w-auto">takes effect after a restart</span>}
            </li>
          ))}
        </ul>
      )}
      <footer className="flex items-center justify-end gap-2 pt-2">
        <button type="button" className={GHOST} onClick={onBack}>Back</button>
        <button type="button" className={BTN} onClick={onDone}>Done</button>
      </footer>
    </section>
  )
}
