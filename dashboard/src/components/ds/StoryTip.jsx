import React from 'react'
import { Link } from 'react-router-dom'
import InfoTip from './InfoTip'
import { useWsTo } from './useHubBase'

/* A page's story as a tooltip (ds/tabStories): one sentence from the page's own data and its one action, behind a small (i) beside the
   title. Props: story ({text, basis, action: {label, to} | {label, select} | null}; null draws nothing), onSelect(id) (for a `select` action),
   testid. */
export default function StoryTip({ story, onSelect, testid = 'story-tip' }) {
  const ws = useWsTo()
  if (!story) return null
  const a = story.action
  return (
    <InfoTip label="What this page says now" testid={testid}>
      <span className="block space-y-1">
        <span className="block" data-testid={`${testid}-text`}>{story.text}</span>
        {story.basis ? <span className="block uppercase tracking-wider text-gray-400">{story.basis}</span> : null}
        {a && a.to ? <Link to={ws(a.to)} className="block text-cyan-300 hover:underline" data-testid={`${testid}-action`}>{a.label} →</Link> : null}
        {a && a.select && onSelect ? <button type="button" onClick={() => onSelect(a.select)} className="block text-left text-cyan-300 hover:underline" data-testid={`${testid}-action`}>{a.label} →</button> : null}
      </span>
    </InfoTip>
  )
}
