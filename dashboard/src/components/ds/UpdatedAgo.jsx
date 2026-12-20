import { oldestAt, swrNote } from '../../ds/swr'
import InfoTip from './InfoTip'
import { useNow } from './usePolling'

/* The marker of a page that remembers its last answer (useLoad `swr`): "updated 40 s ago", with "Refreshing." while the
   read runs again and "Refresh failed (...); showing earlier data." when it did not work. `loads`: the page's useLoad
   states (the oldest one sets the age). Renders nothing until there is something to mark. */
export default function UpdatedAgo({ loads = [] }) {
  const now = useNow(5000)
  const marked = loads.filter(l => l && typeof l.updatedAt === 'number')
  const at = oldestAt(marked)
  const failed = marked.find(l => l.refreshError)
  const note = swrNote({ at, now, revalidating: marked.some(l => l.revalidating), refreshError: failed ? failed.refreshError : '' })
  if (!note) return null
  const tone = note.kind === 'failed' ? 'text-amber-300' : note.stale ? 'text-cyan-300' : 'text-gray-500'
  return (
    <span role="status" data-testid="updated-ago" data-kind={note.kind} className={`text-[11px] font-mono ${tone}`}>
      {note.text}{' '}
      <InfoTip label="About this time">The page shows the last answer it received so it can appear at once, then asks again. This is how old that answer is. If the new request fails, the earlier answer stays and says so; it is never shown as current.</InfoTip>
    </span>
  )
}
