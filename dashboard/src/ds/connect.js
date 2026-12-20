// Connect page model (OC3): pure functions over the catalogue the server sends (GET /api/connect). The catalogue is the
// one source of the snippets (python/context_compiler/connect_catalogue.json); the fill rule is the same as
// connect.py's: {{NAME}} is replaced, an unknown name stays as written. The token is never filled in.

const PLACEHOLDER = /\{\{([A-Z_]+)\}\}/g

/** Replace every {{NAME}} with values[NAME]; an unknown name stays. */
export function fill(template, values) {
  return String(template ?? '').replace(PLACEHOLDER, (m, k) => (Object.prototype.hasOwnProperty.call(values, k) ? String(values[k]) : m))
}

/** A usable proxy address (http or https, no credentials, query or fragment) without a trailing slash; '' otherwise. */
export function cleanUrl(raw) {
  const v = String(raw ?? '').trim().replace(/\/+$/, '')
  if (!v) return ''
  try {
    const u = new URL(v)
    if (!['http:', 'https:'].includes(u.protocol) || !u.hostname || u.username || u.password || u.search || u.hash) return ''
    return v
  } catch { return '' }
}

/** The values to fill: the operator's (editable) proxy URL when valid, else the catalogue's example, flagged. */
export function fillValues(catalogue, proxyUrl, dashboardUrl) {
  const ph = (catalogue && catalogue.placeholders) || {}
  const proxy = cleanUrl(proxyUrl)
  const dash = cleanUrl(dashboardUrl)
  return { values: { ...ph, ...(proxy ? { PROXY_URL: proxy } : {}), ...(dash ? { DASHBOARD_URL: dash } : {}) },
    proxyIsExample: !proxy, dashboardIsExample: !dash }
}

/** The snippets of one path, each filled. */
export function snippetRows(catalogue, pathId, values) {
  return ((catalogue && catalogue.snippets) || []).filter(s => s.path === pathId)
    .map(s => ({ ...s, text: fill(s.template, values) }))
}

/** Group rows by `group`, keeping the catalogue's order. */
export function groupRows(rows) {
  const out = []
  for (const r of rows) {
    let g = out.find(x => x.group === r.group)
    if (!g) { g = { group: r.group, rows: [] }; out.push(g) }
    g.rows.push(r)
  }
  return out
}

/** "Not covered" lines of a path. */
export function notCovered(catalogue, pathId) {
  return ((catalogue && catalogue.not_covered) || []).filter(n => n.path === pathId).map(n => n.text)
}

/** The passive check's state from the last-seen answer: idle (not started) | waiting | received | unreachable. */
export function checkState(answer, started) {
  if (!started) return 'idle'
  if (!answer) return 'waiting'
  if (answer.reachable === false) return 'unreachable'
  return answer.seen ? 'received' : 'waiting'
}

/** One line for the received request. */
export function receivedLine(latest) {
  if (!latest) return ''
  const bits = [`${latest.route || 'a request'} answered ${latest.status || '?'}`]
  if (latest.client) bits.push(`client ${latest.client}`)
  if (latest.model) bits.push(`model ${latest.model}`)
  return bits.join(', ')
}

/** A refused request was still SEEN: say what that means, so the operator fixes the credential, not the URL. */
export function receivedMeaning(latest) {
  if (!latest) return ''
  const s = Number(latest.status)
  if (s >= 200 && s < 300) return 'The proxy received it and the provider answered.'
  if (s === 401 || s === 403) return 'The proxy received it but refused the credential. The URL is right; check the workspace token.'
  if (s >= 400) return 'The proxy received it and answered with an error. The URL is right; open the Runs page for the reason.'
  return 'The proxy received it.'
}

/** The status strip: key, label, value, ok (true / false / null for neutral). */
export function statusItems(page) {
  const st = (page && page.status) || {}
  const items = [
    { key: 'proxy', label: 'Proxy', value: st.proxy_reachable ? 'reachable' : 'not reachable from the dashboard', ok: !!st.proxy_reachable },
    { key: 'mode', label: 'Mode', value: st.mode || 'local', ok: null },
  ]
  if (st.mode === 'shared') {
    const p = st.placement
    items.push({ key: 'placement', label: 'Embedded SDK in this workspace',
      value: !st.placement_known ? 'not readable' : (p === 'proxy_or_embedded' ? 'allowed' : 'not allowed (proxy only)'),
      ok: st.placement_known ? p === 'proxy_or_embedded' : null })
  }
  return items
}

/** The proxy URL line: what it is and where it came from. */
export function proxyUrlNote(info) {
  if (!info) return ''
  if (info.source === 'CC_PROXY_URL') return 'From CC_PROXY_URL on this install.'
  if (info.source === 'default') return 'The local default, not read from your configuration. Edit it if agents use another address.'
  return info.guidance || 'Not known. Set CC_PROXY_URL, or type the address agents use.'
}
