import test from 'node:test'
import assert from 'node:assert/strict'
import {
  clientsFromSearch, clientsToSearch, toggleClient, clientsParam, clientLabel, clientTitle, clientChips,
  chipAriaLabel, announce, focusMove, unavailableNote, usageView, liveText, readUsage, allSelected, filterScopeNote, controlState, capNote, MAX_TOKENS, MAX_TOKEN_CHARS,
} from './clientFilter.js'

const all = ['claude_code', 'codex', 'legacy', '']
const list = [
  { client: 'claude_code', label: 'Claude Code', runs: 3, calls: 40 },
  { client: 'codex', label: 'Codex', runs: 2, calls: 7 },
  { client: 'legacy', label: 'legacy', runs: 1, calls: 2 },
  { client: '', label: '(unknown)', runs: 0, calls: 5 },
]

test('absent or empty clients means all', () => {
  assert.deepEqual(clientsFromSearch(''), [])
  assert.deepEqual(clientsFromSearch('?range=7d'), [])
  assert.deepEqual(clientsFromSearch('clients='), [])
  assert.equal(clientsParam([]), '')
})
test('round trip keeps range and model params', () => {
  const s = clientsToSearch('?range=7d&model=opus&clients=codex', ['claude_code', 'codex'], all)
  const p = new URLSearchParams(s)
  assert.equal(p.get('range'), '7d'); assert.equal(p.get('model'), 'opus'); assert.equal(p.get('clients'), 'claude_code,codex')
  assert.deepEqual(clientsFromSearch(s), ['claude_code', 'codex'])
})
test('none or every client removes the param, other params stay', () => {
  assert.equal(clientsToSearch('range=7d&clients=codex', [], all), 'range=7d')
  assert.equal(clientsToSearch('range=7d&clients=codex', all, all), 'range=7d')
  assert.equal(clientsToSearch('clients=codex', [], all), '')
})
test('toggling the last selected chip returns to all', () => {
  assert.deepEqual(toggleClient([], 'codex', all), ['codex'])
  assert.deepEqual(toggleClient(['codex'], 'codex', all), [])
  assert.deepEqual(toggleClient(['codex'], 'legacy', all), ['codex', 'legacy'])
  assert.deepEqual(toggleClient(['codex', 'legacy'], 'codex', all), ['legacy'])
})
test('selecting every chip returns to all', () => {
  assert.deepEqual(toggleClient(['claude_code', 'codex', 'legacy'], '', all), [])
})
test('unknown and legacy are their own chips; unknown is encoded as (unknown) in the URL', () => {
  const chips = clientChips(list, [])
  assert.deepEqual(chips.map(c => c.label), ['Claude Code', 'Codex', 'Legacy', '(unknown)'])
  assert.equal(chips.find(c => c.client === 'legacy').hint, 'runs recorded before client detection')
  assert.equal(chips.find(c => c.client === '').hint, '')
  assert.equal(clientsParam(['']), '(unknown)')
  assert.deepEqual(clientsFromSearch('clients=(unknown),codex'), ['', 'codex'])
})
test('labels come from the id, no table', () => {
  assert.equal(clientLabel('gemini_cli'), 'Gemini Cli')
  assert.equal(clientLabel('claude_code'), 'Claude Code')
  assert.equal(clientLabel(''), '(unknown)')
  assert.equal(clientLabel(null), '(unknown)')
})
test('title names the selection', () => {
  assert.equal(clientTitle([], all), 'All clients')
  assert.equal(clientTitle(all, all), 'All clients')
  assert.equal(clientTitle(['codex'], all), 'Codex only')
  assert.equal(clientTitle(['codex', 'claude_code'], all), 'Claude Code + Codex')
})
test('a selected client missing from the list stays selected with count 0', () => {
  const chips = clientChips(list, ['gemini_cli'])
  const g = chips.find(c => c.client === 'gemini_cli')
  assert.ok(g); assert.equal(g.count, 0); assert.equal(g.pressed, true); assert.match(g.hint, /no calls in this window/)
  assert.equal(chips.filter(c => c.pressed).length, 1)
})
test('chips: counts, pressed state, accessible label', () => {
  const chips = clientChips(list, ['codex'])
  const c = chips.find(x => x.client === 'codex')
  assert.equal(c.count, 7); assert.equal(c.pressed, true)
  assert.equal(chipAriaLabel(c), 'Codex, 7 calls, selected')
  assert.equal(chipAriaLabel(chips[0]), 'Claude Code, 40 calls, not selected')
  assert.equal(chipAriaLabel({ label: 'X', count: 1, pressed: false }), 'X, 1 call, not selected')
})
test('forged URL values are ignored, not crashed on', () => {
  const long = 'x'.repeat(MAX_TOKEN_CHARS + 1)
  assert.deepEqual(clientsFromSearch(`clients=${long},codex`), ['codex'])
  assert.deepEqual(clientsFromSearch('clients=a%00b,codex'), ['codex'])
  assert.deepEqual(clientsFromSearch('clients=codex,codex, codex'), ['codex'])
  const many = Array.from({ length: 40 }, (_, i) => 'c' + i).join(',')
  assert.equal(clientsFromSearch('clients=' + many).length, MAX_TOKENS)
  assert.deepEqual(clientsFromSearch('clients=%E0%A4%A'), [])
  assert.deepEqual(clientsFromSearch(undefined), [])
  assert.deepEqual(clientChips(null, null), [])
  assert.deepEqual(toggleClient(null, 'codex', null), ['codex'])
})
test('announcement text', () => {
  assert.equal(announce([], list), 'Showing all clients, 54 calls')
  assert.equal(announce(['codex'], list), 'Showing Codex only, 7 calls')
  assert.equal(announce(['codex', 'legacy'], list), '2 clients selected, 9 calls')
})
test('keyboard: arrows move focus with wrap; space and enter are left to the button', () => {
  assert.equal(focusMove('ArrowRight', 0, 4), 1); assert.equal(focusMove('ArrowRight', 3, 4), 0)
  assert.equal(focusMove('ArrowLeft', 0, 4), 3); assert.equal(focusMove('ArrowDown', 1, 4), 2)
  assert.equal(focusMove('Home', 2, 4), 0); assert.equal(focusMove('End', 0, 4), 3)
  assert.equal(focusMove('a', 1, 4), null)
  assert.equal(focusMove(' ', 1, 4), null); assert.equal(focusMove('Enter', 1, 4), null)
})
test('a 503 says the filter is unavailable', () => {
  assert.match(unavailableNote(503), /client filter is unavailable/i)
  assert.equal(unavailableNote(200), '')
})
test('selection is capped at 16 tokens; a 17th is ignored', () => {
  const sixteen = Array.from({ length: MAX_TOKENS }, (_, i) => 'c' + i)
  const wide = [...sixteen, 'extra', 'more']
  assert.deepEqual(toggleClient(sixteen, 'extra', wide), sixteen)
  assert.deepEqual(toggleClient(sixteen, 'c0', wide).length, 15)
  const s = clientsToSearch('', [...sixteen, 'extra'], wide)
  assert.equal(clientsFromSearch(s).length, MAX_TOKENS)
  assert.equal(new URLSearchParams(s).get('clients').split(',').length, MAX_TOKENS)
})
test('length counts code points like the server', () => {
  const ok = '\u{1F600}'.repeat(MAX_TOKEN_CHARS)
  const bad = '\u{1F600}'.repeat(MAX_TOKEN_CHARS + 1)
  assert.deepEqual(clientsFromSearch('clients=' + encodeURIComponent(ok)), [ok])
  assert.deepEqual(clientsFromSearch('clients=' + encodeURIComponent(bad)), [])
})
test('odd values are plain strings', () => {
  assert.deepEqual(clientsFromSearch('clients=__proto__,constructor'), ['__proto__', 'constructor'])
  assert.equal(clientLabel('__proto__'), 'Proto')
  assert.deepEqual(clientsFromSearch('clients=100%25,%'), ['100%', '%'])
  const s = clientsToSearch('', ['100%'], ['100%', 'x'])
  assert.deepEqual(clientsFromSearch(s), ['100%'])
  assert.deepEqual(clientsFromSearch('clients=' + 'a'.repeat(100000)), [])
  assert.deepEqual(clientChips([{ client: '__proto__', calls: 1 }], ['__proto__'])[0].pressed, true)
})
test('a failed filtered load never keeps the previous figures', () => {
  const prev = { totals: { requests: 9 } }
  const fresh = { totals: { requests: 2 } }
  assert.deepEqual(usageView({ clientsQ: 'codex', ok: true, data: fresh, prev }), { data: fresh, note: '' })
  const f = usageView({ clientsQ: 'codex', ok: false, data: null, prev })
  assert.equal(f.data, null); assert.match(f.note, /could not load/i)
  assert.deepEqual(usageView({ clientsQ: '', ok: false, data: null, prev }), { data: prev, note: '' })
  assert.equal(usageView({ clientsQ: '', ok: true, data: { totals: { requests: 9 } }, prev }).data, prev)
})
test('live text changes only when the selection changes', () => {
  const a = liveText(null, ['codex'], list)
  assert.equal(a.text, 'Showing Codex only, 7 calls')
  const polled = liveText(a, ['codex'], list.map(r => (r.client === 'codex' ? { ...r, calls: 8 } : r)))
  assert.equal(polled, a)
  const b = liveText(a, ['codex', 'legacy'], list)
  assert.notEqual(b, a); assert.match(b.text, /2 clients selected/)
})

const resp = (status, body) => ({ status, ok: status >= 200 && status < 300, json: async () => body })
test('readUsage: filtered ok, failed, and 503 fallback decided by HTTP status', async () => {
  const urls = []
  const mk = map => async u => { urls.push(u); return map(u) }
  const good = { hourly: [1] }
  let r = await readUsage(mk(() => resp(200, good)), '/api/llm-usage?hours=24', 'codex,legacy')
  assert.deepEqual(r, { ok: true, data: good, fellBack: false })
  assert.match(urls[0], /&clients=codex,legacy$/)
  r = await readUsage(mk(() => resp(500, {})), '/api/llm-usage?hours=24', 'codex')
  assert.deepEqual(r, { ok: false, data: null, fellBack: false, status: 500, error: 'request failed (HTTP 500)' })
  r = await readUsage(async () => { throw new Error('net') }, '/api/llm-usage?hours=24', 'codex')
  assert.equal(r.ok, false)
  const calls = []
  r = await readUsage(async u => { calls.push(u); return u.includes('clients=') ? resp(503, { error: 'x' }) : resp(200, good) }, '/api/llm-usage?hours=24', 'codex')
  assert.deepEqual(r, { ok: true, data: good, fellBack: true }); assert.equal(calls.length, 2)
  // a 400 whose text mentions "unavailable" is not a fallback
  r = await readUsage(async () => resp(400, { error: 'unavailable' }), '/api/llm-usage?hours=24', 'codex')
  assert.equal(r.fellBack, false); assert.equal(r.ok, false)
  r = await readUsage(mk(() => resp(200, good)), '/api/llm-usage?hours=24', '')
  assert.equal(urls.at(-1), '/api/llm-usage?hours=24')
})
test('scope note names what the filter reaches on each page', () => {
  assert.equal(filterScopeNote(['the cache-hit trend (the Cache hit rate figure is not)']), 'Filtered by client: this panel and the cache-hit trend (the Cache hit rate figure is not). Other tiles show all clients.')
  assert.equal(filterScopeNote([]), 'Filtered by client: this panel. Other tiles show all clients.')
  assert.equal(filterScopeNote(['a', 'b']), 'Filtered by client: this panel, a and b. Other tiles show all clients.')
})
test('control state: sticky unavailable disables; a list outage keeps the selection clearable', () => {
  let c = controlState({ unavailable: 503, listDown: false, selected: ['codex'] })
  assert.equal(c.disabled, true); assert.match(c.note, /showing all clients/i)
  c = controlState({ unavailable: 0, listDown: true, selected: ['codex', ''] })
  assert.equal(c.disabled, false); assert.match(c.note, /client list could not be loaded/i); assert.match(c.note, /Codex, \(unknown\)/)
  c = controlState({ unavailable: 0, listDown: true, selected: [] })
  assert.equal(c.disabled, false); assert.match(c.note, /client list could not be loaded/i)
  c = controlState({ unavailable: 0, listDown: false, selected: ['codex'] })
  assert.deepEqual(c, { disabled: false, note: '' })
})
test('cap note appears only when a click would be ignored', () => {
  const sixteen = Array.from({ length: MAX_TOKENS }, (_, i) => 'c' + i)
  assert.match(capNote(sixteen, 'extra'), /at most 16/i)
  assert.equal(capNote(sixteen, 'c1'), '')
  assert.equal(capNote(['codex'], 'legacy'), '')
})
test('live text is announced again once the list has loaded', () => {
  const a = liveText(null, ['codex'], [])
  const b = liveText(a, ['codex'], list)
  assert.notEqual(a, b); assert.equal(b.text, 'Showing Codex only, 7 calls')
})

test('unfiltered failure keeps the server text and status', async () => {
  let r = await readUsage(async () => resp(500, { error: 'database is down' }), '/api/llm-usage?hours=24', '')
  assert.equal(r.ok, false); assert.equal(r.status, 500); assert.equal(r.error, 'database is down')
  r = await readUsage(async () => resp(422, { detail: 'bad hours' }), '/api/llm-usage?hours=24', '')
  assert.equal(r.error, 'bad hours')
  r = await readUsage(async () => resp(401, {}), '/api/llm-usage?hours=24', '')
  assert.match(r.error, /sign in again/)
})
test('All is selected iff the URL has no selection (both rows on a page derive it from the URL only)', () => {
  const chips = clientChips([], ['codex'])
  assert.equal(allSelected([], ['codex']), false)
  assert.equal(chips.length, 1); assert.equal(chips[0].pressed, true)
  assert.equal(allSelected(list, []), true)
  assert.equal(allSelected(list, ['codex']), false)
  assert.equal(allSelected(list, all), false)  // never in the URL: selecting every chip drops the param
  assert.equal(allSelected([], []), true)
  const c = controlState({ unavailable: 0, listDown: true, selected: ['codex'] })
  assert.equal(c.disabled, false)
})
