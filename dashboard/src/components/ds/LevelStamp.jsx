import React from 'react'
import { stampText } from '../../ds/viewLevel'

/* Under a page title: which level the figures below answer for ("Department level: rolled up over 3 workspaces"), printed
   only when the server answered a department or organization request. `note` carries what that level cannot place. */
export default function LevelStamp({ data }) {
  const text = stampText(data)
  if (!text) return null
  return (
    <p className="text-xs font-mono text-cyan-300" data-testid="level-stamp" role="note">
      {text}{data.note ? <span className="text-gray-400"> · {data.note}</span> : null}
    </p>
  )
}
