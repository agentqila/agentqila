import { useCallback, useEffect, useState, useSyncExternalStore } from 'react'
import { apiFetch, scope } from '../api'
const subscribeScope = listener => scope.subscribe(listener)
const scopeEpoch = () => scope.epoch

// Shared bits of the outcome-evaluation sections (plan 2026-11-07, Task 18). Plain tables; every number arrives formatted
// by ds/evalView.js from what the server computed.
export const TONE = { ok: 'text-green-400', bad: 'text-red-400', warn: 'text-yellow-400', muted: 'text-gray-400' }

export async function readJson(res) {
  try { return await res.json() } catch { return {} }
}

// GET `path` (null = do not fetch). Returns { data, status, error, reload }. The body of a refusal is kept in `data`.
export function useEvalGet(path) {
  const epoch = useSyncExternalStore(subscribeScope, scopeEpoch, scopeEpoch)
  const [state, setState] = useState({ data: null, status: 0, error: '', loading: !!path })
  const [tick, setTick] = useState(0)
  useEffect(() => {
    if (!path) { setState({ data: null, status: 0, error: '', loading: false, epoch }); return undefined }
    let live = true
    setState({ data: null, status: 0, error: '', loading: true, epoch })
    apiFetch(path).then(async r => {
      const data = await readJson(r)
      if (live && epoch === scope.epoch) setState({ data, status: r.status, error: r.ok ? '' : (data.error || 'The request failed.'), loading: false, epoch })
    }).catch(() => { if (live && epoch === scope.epoch) setState({ data: null, status: 0, error: 'The request failed.', loading: false, epoch }) })
    return () => { live = false }
  }, [path, tick, epoch])
  const reload = useCallback(() => setTick(t => t + 1), [])
  return { ...(state.epoch === epoch ? state : { data: null, status: 0, error: '', loading: !!path }), reload }
}

export async function postJson(path, body) {
  try {
    const r = await apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    return { ok: r.ok, status: r.status, data: await readJson(r) }
  } catch {
    return { ok: false, status: 0, data: { error: 'The request failed.' } }
  }
}

export function Th({ children }) {
  return <th className="px-3 py-2 text-left text-[11px] font-mono uppercase text-gray-500">{children}</th>
}
export function Td({ children, tone = '', title }) {
  return <td title={title} className={`px-3 py-2 text-xs ${TONE[tone] || 'text-gray-300'}`}>{children}</td>
}
export function Note({ children, testid }) {
  return children ? <p className="text-[11px] font-mono text-gray-500" data-testid={testid}>{children}</p> : null
}

export async function downloadLabels(runId = '') {
  const res = await apiFetch(`/api/eval/review/labels.csv${runId ? `?run_id=${encodeURIComponent(runId)}` : ''}`)
  if (!res.ok) return false
  const blob = await res.blob()
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = 'eval-labels.csv'
  a.click()
  URL.revokeObjectURL(a.href)
  return true
}

export async function putJson(path, body) {
  try {
    const r = await apiFetch(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    return { ok: r.ok, status: r.status, data: await readJson(r) }
  } catch {
    return { ok: false, status: 0, data: { error: 'The request failed.' } }
  }
}
