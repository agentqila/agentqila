import React from 'react'
import { noDataText } from '../../ds/capture/registry'
import { useStore } from '../../store'
import { sourceNote } from '../../ds/sources'
import { isPlanned } from '../../ds/capture/planned'
import { usePlannedShown } from '../../ds/capture/usePlanned'

/* An element whose data the backend does not provide yet: it keeps its place and size, says "No data"; the why and what would enable it are in the tooltip. Never a sample value. Props: id (key of the data-capture register, ds/capture/registry),
   or reason + enable for a one-off; compact (one inline line, for tiles and table cells); className. */
export default function NoData({ id, reason, enable, compact = false, className = '', label = 'No data' }) {
  const shown = usePlannedShown()
  const cause = useStore((s) => sourceNote(s.sources))
  if (id && isPlanned(id) && !shown) return null   // not built: hidden unless Show planned features is on
  const t = noDataText(id)
  const why = reason || t.why
  const how = enable || t.enable
  // When a data source is down or silent, say so: that may be why the data is missing (the sources chip has the detail).
  // One short word on screen; the reason, what would enable it and any source note live in the tooltip, so every
  // empty element reads the same and takes the same room.
  const tip = [t.title, why, how ? `Would enable it: ${how}` : '', cause].filter(Boolean).join(' ')
  return (
    <span className={`text-[11px] font-mono text-gray-500 cursor-help ${className}`} data-testid="no-data" data-capture-id={id || ''} data-capture={id || ''}
      title={tip} aria-label={tip}>{label}</span>
  )
}
