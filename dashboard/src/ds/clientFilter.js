/* Client filter helpers (pure, no React). The chips, the URL state (?clients=a,b) and the wording live here so the
   per-model panel, the time-use view and the call list share one behaviour. No client name appears in this file:
   labels come from the id. Limits match the server (cc_rules::client_filter): 16 tokens of at most 32 characters. */

import { sameJson } from './keepWhileRefreshing.js'

export const MAX_TOKENS = 16
export const MAX_TOKEN_CHARS = 32
export const UNKNOWN_TOKEN = '(unknown)'
const LEGACY = 'legacy'
const LEGACY_HINT = 'runs recorded before client detection'

const arr = x => (Array.isArray(x) ? x : [])
// eslint-disable-next-line no-control-regex
const BAD = /[\u0000-\u001f\u007f\ufffd]/

/** Tokens from a raw comma list: trimmed, empties dropped, `(unknown)` -> '', duplicates, control characters and
 *  over-long tokens ignored, at most MAX_TOKENS kept. Never throws. */
function parseTokens(raw) {
  const out = []
  for (const part of String(raw == null ? '' : raw).split(',')) {
    const t = part.trim()
    if (!t || [...t].length > MAX_TOKEN_CHARS || BAD.test(t)) continue
    const c = t === UNKNOWN_TOKEN ? '' : t
    if (!out.includes(c)) out.push(c)
    if (out.length >= MAX_TOKENS) break
  }
  return out
}

function params(search) {
  try { return new URLSearchParams(String(search == null ? '' : search).replace(/^\?/, '')) } catch { return new URLSearchParams() }
}

/** The selected clients in a location search string; [] (everything) when absent, empty or unusable. */
export function clientsFromSearch(search) {
  return parseTokens(params(search).get('clients'))
}

/** The `a,b` query value; '' for all. The unknown client is written `(unknown)`. */
export function clientsParam(selected) {
  return arr(selected).map(c => (c === '' ? UNKNOWN_TOKEN : c)).join(',')
}

const covers = (selected, all) => arr(all).length > 0 && arr(all).every(c => arr(selected).includes(c))

/** The search string (no leading '?') with `clients` set; every other param is kept. None or every client removes it. */
export function clientsToSearch(search, selected, all) {
  const p = params(search)
  p.delete('clients')
  const rest = p.toString()
  const sel = arr(selected).slice(0, MAX_TOKENS)
  if (!sel.length || covers(sel, all)) return rest
  const value = clientsParam(sel).split(',').map(encodeURIComponent).join(',')
  return (rest ? rest + '&' : '') + 'clients=' + value
}

/** Selection after clicking a chip. Removing the last chip, or selecting every chip, goes back to all ([]). */
export function toggleClient(selected, client, all) {
  const sel = arr(selected)
  if (!sel.includes(client) && sel.length >= MAX_TOKENS) return sel  // the server accepts at most 16
  const next = sel.includes(client) ? sel.filter(c => c !== client) : [...sel, client]
  return covers(next, all) ? [] : next
}

/** Display name from the id: `_`/`-` become spaces, words title-cased; '' is `(unknown)`. */
export function clientLabel(client) {
  if (client === '' || client == null) return UNKNOWN_TOKEN
  return String(client).split(/[_\-\s]+/).filter(Boolean).map(w => w[0].toUpperCase() + w.slice(1)).join(' ')
}

/** Panel title: "All clients" | "Codex only" | "Claude Code + Codex". */
export function clientTitle(selected, all) {
  const sel = arr(selected)
  if (!sel.length || covers(sel, all)) return 'All clients'
  const order = arr(all)
  const sorted = [...sel].sort((a, b) => {
    const ia = order.indexOf(a), ib = order.indexOf(b)
    return (ia < 0 ? 1e9 : ia) - (ib < 0 ? 1e9 : ib)
  })
  const names = sorted.map(clientLabel)
  return names.length === 1 ? `${names[0]} only` : names.join(' + ')
}

/** One chip per listed client, then any selected client the list lacks (shown with count 0, so a shared link never
 *  silently changes). Rows are `/api/clients` rows {client, runs, calls}. */
export function clientChips(list, selected) {
  const sel = arr(selected)
  const rows = arr(list).filter(r => r && typeof r.client === 'string')
  const seen = new Set(rows.map(r => r.client))
  const extra = sel.filter(c => !seen.has(c)).map(c => ({ client: c, calls: 0, absent: true }))
  return [...rows, ...extra].map(r => ({
    client: r.client,
    label: clientLabel(r.client),
    count: Number.isFinite(r.calls) ? r.calls : 0,
    pressed: sel.includes(r.client),
    hint: r.client === LEGACY ? LEGACY_HINT : r.absent ? 'no calls in this window' : '',
  }))
}

/** Screen-reader name of a chip: "Codex, 7 calls, selected". */
export function chipAriaLabel(chip) {
  return `${chip.label}, ${chip.count} call${chip.count === 1 ? '' : 's'}, ${chip.pressed ? 'selected' : 'not selected'}`
}

/** Live-region text after a change. */
export function announce(selected, list) {
  const chips = clientChips(list, selected)
  const all = chips.map(c => c.client)
  const sel = arr(selected)
  const calls = n => `${n} call${n === 1 ? '' : 's'}`
  if (!sel.length || covers(sel, all)) return `Showing all clients, ${calls(chips.reduce((s, c) => s + c.count, 0))}`
  const picked = chips.filter(c => c.pressed)
  const n = picked.reduce((s, c) => s + c.count, 0)
  return picked.length === 1 ? `Showing ${clientTitle(sel, all)}, ${calls(n)}` : `${picked.length} clients selected, ${calls(n)}`
}

/** Index to focus after an arrow/Home/End key among `n` chips (wraps); null for other keys. */
export function focusMove(key, index, n) {
  if (n <= 0) return null
  if (key === 'ArrowRight' || key === 'ArrowDown') return (index + 1) % n
  if (key === 'ArrowLeft' || key === 'ArrowUp') return (index - 1 + n) % n
  if (key === 'Home') return 0
  if (key === 'End') return n - 1
  return null
}

/** What the live region says: unchanged (same object) unless the selection changed, so a poll that only moves the
 *  counts is not announced. `prev` is the last {key, text} or null. */
export function liveText(prev, selected, list) {
  const key = clientsParam(arr(selected)) + (arr(list).length ? '|loaded' : '|pending')  // re-announce once counts exist
  if (prev && prev.key === key) return prev
  return { key, text: announce(selected, list) }
}

/** The usage figures to show after a read. A failed read of a FILTERED view clears the figures (never the previous,
 *  possibly other-client, ones) and says so; an unfiltered refresh keeps what is shown. */
export function usageView({ clientsQ, ok, data, prev }) {
  if (!ok || data == null) {
    return clientsQ ? { data: null, note: 'Could not load figures for the selected clients.' } : { data: prev == null ? null : prev, note: '' }
  }
  return { data: sameJson(prev, data) ? prev : data, note: '' }
}

/** Why the control is disabled when the server answers 503 (an older core without the filter). */
export function unavailableNote(status) {
  return status === 503 ? 'The client filter is unavailable: the running core does not support it yet; showing all clients.' : ''
}

/** Read /api/llm-usage for a selection. `fetcher(url)` returns a Response. A 503 on the filtered read (older core)
 *  falls back to the unfiltered read, reported as fellBack; any other failure is {ok:false}. Decided on the HTTP status only. */
export async function readUsage(fetcher, base, clientsQ) {
  const get = async url => {
    try {
      const r = await fetcher(url)
      let body = null
      try { body = await r.json() } catch { body = null }
      if (r.ok && body != null) return { status: r.status, data: body }
      const msg = r.status === 401 ? 'Not authorized — sign in again.'
        : (body && (body.error || (typeof body.detail === 'string' && body.detail))) || `request failed (HTTP ${r.status})`
      return { status: r.status, data: null, error: String(msg) }
    } catch (e) { return { status: 0, data: null, error: String(e && e.message ? e.message : e) } }
  }
  const q = clientsQ ? await get(`${base}&clients=${clientsQ.split(',').map(encodeURIComponent).join(',')}`) : null
  if (q && q.data != null) return { ok: true, data: q.data, fellBack: false }
  if (q && q.status !== 503) return { ok: false, data: null, fellBack: false, status: q.status, error: q.error }
  const u = await get(base)
  return u.data != null ? { ok: true, data: u.data, fellBack: !!q } : { ok: false, data: null, fellBack: false, status: u.status, error: u.error }
}

/** The line saying what the filter reaches; `also` lists other figures on the page that follow it. */
export function filterScopeNote(also) {
  const parts = ['this panel', ...arr(also)]
  const what = parts.length === 1 ? parts[0] : parts.slice(0, -1).join(', ') + ' and ' + parts[parts.length - 1]
  return `Filtered by client: ${what}. Other tiles show all clients.`
}

/** The line over the Runs page's charts when its Client select is set: which figures follow it and which cover every client
 *  (the pipeline, the path split and the trends are not filtered by client on the server, as on the Overview). */
export function chartsScopeNote(client) {
  return `Client: ${clientLabel(client)}. LLM spend follows it. The pipeline, paths and trends show all clients.`
}

/** Whether the chips are disabled and what to say. Only the sticky "filter unavailable" answer of the usage read
 *  disables them; a failed client LIST keeps the selection applied and clearable. */
export function controlState({ unavailable, listDown, selected }) {
  if (unavailable) return { disabled: true, note: unavailableNote(503) }
  if (listDown) {
    const sel = arr(selected)
    return { disabled: false, note: 'The client list could not be loaded' + (sel.length ? `; showing figures for: ${sel.map(clientLabel).join(', ')}.` : '.') }
  }
  return { disabled: false, note: '' }
}

/** Note for a click the 16-client cap would ignore. */
export function capNote(selected, client) {
  const sel = arr(selected)
  return !sel.includes(client) && sel.length >= MAX_TOKENS ? `At most ${MAX_TOKENS} clients can be selected.` : ''
}

/** True iff the URL carries no selection. The All state (and the title) derive from the URL selection only, so two
 *  chip rows on one page cannot disagree; selecting every chip already drops the param (toggleClient). With the list
 *  down and a selection, All is off. (Replaces the Task 3b list-coverage rule.) */
export function allSelected(list, selected) {
  return arr(selected).length === 0
}
