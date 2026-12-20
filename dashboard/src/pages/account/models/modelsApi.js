import { apiFetch } from '../../../api'

// The calls of the Model connections page. Every answer is the server's (Rust decides); a failed call becomes {status, data:{error}}.
export async function send(method, path, body) {
  try {
    const r = await apiFetch(path, { method, keepSession: true, headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
    let data = {}
    try { data = await r.json() } catch { data = {} }
    return { status: r.status, ok: r.ok, data }
  } catch {
    return { status: 0, ok: false, data: { error: 'request_failed', message: 'The request failed. Check that the server is running.' } }
  }
}

export const loadAll = async () => {
  const [schema, bindings, connections] = await Promise.all([send('GET', '/api/models/schema'), send('GET', '/api/models/bindings'), send('GET', '/api/models/connections')])
  const bad = [schema, bindings, connections].find(r => !r.ok)
  if (bad) return { error: bad.status === 403 ? 'Only an administrator may open this page.' : (bad.data.message || 'Model connections could not be read.') }
  return { schema: schema.data, bindings: bindings.data, connections: connections.data }
}
