import { useEffect, useState } from 'react'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import useLoad from '../ds/useLoad'

// The only network calls of the Judges pages. Reads never make a model call; the two that do (a judge test, a collection apply)
// are only ever sent from their explicit buttons.

/** GET a JSON answer; throws with the API's message when it fails. */
export const jget = (path) => fetchJson(path)

/** Send a JSON body: {ok, status, data}. Never throws (a network failure is {ok:false, status:0}). */
export async function jsend(method, path, body) {
  try {
    const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
    let data = {}
    try { data = await r.json() } catch { data = {} }
    return { ok: r.ok, status: r.status, data }
  } catch {
    return { ok: false, status: 0, data: { error: 'The request failed.' } }
  }
}

/** The schema every page builds its dropdowns from: [{loading, data, error}, reload]. */
export const useJudgeSchema = () => useLoad(() => jget('/api/judges/schema'), [])

/** Published versions of the chosen target (a judge or a collection), read from its detail. */
export function useTargetVersions(kind, id, get) {
  const [versions, setVersions] = useState([])
  useEffect(() => {
    if (!id) { setVersions([]); return undefined }
    let live = true
    get(kind === 'collection' ? `/api/judge-collections/${encodeURIComponent(id)}` : `/api/judges/${encodeURIComponent(id)}`)
      .then((d) => { if (live) setVersions((d.versions || []).filter((v) => v && v.state === 'published').map((v) => v.version)) })
      .catch(() => { if (live) setVersions([]) })
    return () => { live = false }
  }, [kind, id]) // eslint-disable-line react-hooks/exhaustive-deps
  return versions
}

