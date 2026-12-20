import React, { useRef } from 'react'
import useLoad from './useLoad'
import { fetchJson } from '../../runsShared'
import { levelChipLabel } from '../../ds/levelChip'
import { levelsQuery } from '../../ds/scopeFilter'

// One tone per level, all from the dashboard's own light and dark tokens; the word is always printed (colour is never the
// only signal), and `detail` (where: the departments or workspaces) rides in the title and after the word.
const TONE = {
  organization: 'border-cyan-400/40 bg-cyan-400/10 text-cyan-300',
  department: 'border-violet-400/40 bg-violet-400/10 text-violet-300',
  workspace: 'border-emerald-400/40 bg-emerald-400/10 text-emerald-300',
  personal: 'border-white/10 bg-white/5 text-gray-300',
  instance: 'border-amber-400/40 bg-amber-400/10 text-amber-300',
}

/** A small "Level" chip: `level` is a SCOPES key (organization, department, workspace, personal, instance). */
export default function LevelChip({ level, detail = '', testid }) {
  if (!level) return null
  const label = levelChipLabel(level)
  return (
    <span data-testid={testid || `level-chip-${level}`} title={detail ? `${label}: ${detail}` : label}
      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full border cc-text-meta whitespace-nowrap ${TONE[level] || TONE.personal}`}>
      {label}{detail ? <span className="text-gray-400 max-w-[14rem] truncate">· {detail}</span> : null}
    </span>
  )
}

/** The levels of the people on Admin > Users and Groups (GET /api/account/levels): `{users: {id: {...}}, groups: {...}}`,
 *  or null while it loads or when the server cannot answer (the column is then simply empty, never a wrong chip). */
export function usePeopleLevels() {
  const [{ data }] = useLoad(() => fetchJson('/api/account/levels').catch(() => null), [])
  return data || null
}

/** The people's levels, workspaces and departments with the chosen filter applied by the server (GET /api/account/levels
 *  with `workspace` / `department`). Unlike usePeopleLevels it reports a failure and the wait for a changed filter, and it
 *  keeps the last answer on screen meanwhile: `{levels, loading, error, settling}`; `settling` is true while the answer
 *  on screen is for another filter (the page then waits rather than showing rows the new filter would drop). */
export function useScopedLevels(filter) {
  const query = levelsQuery(filter)
  const last = useRef({ query: null, data: null })
  const [{ data, loading, error }] = useLoad(() => fetchJson(`/api/account/levels${query}`), [query])
  if (data) last.current = { query, data }
  const settling = !error && !!last.current.data && last.current.query !== query
  return { levels: last.current.data || null, loading: loading && !last.current.data, error: error || '', settling }
}
