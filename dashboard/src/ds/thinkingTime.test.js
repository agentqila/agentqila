import { test } from 'node:test'
import assert from 'node:assert/strict'
import { formatDuration, spokenDuration, timeCell, callTiming, modelThinking, callsBase, callsState, callsView, callsEmptyText, nextOpen, STALE, callsScope, readCalls, estimateTitle, helpText, timingDetail, ESTIMATE_TITLE, MEASURED, DEFAULT_SPEED, NONE } from './thinkingTime.js'

test('durations: ms, s, min; missing is "—", never 0', () => {
  assert.equal(formatDuration(0), '0ms')
  assert.equal(formatDuration(850.4), '850ms')
  assert.equal(formatDuration(1500), '1.5s')
  assert.equal(formatDuration(59_940), '59.9s')
  assert.equal(formatDuration(90_000), '1.5min')
  assert.equal(formatDuration(null), '—'); assert.equal(formatDuration(undefined), '—')
  assert.equal(formatDuration(-5), '—'); assert.equal(formatDuration(NaN), '—'); assert.equal(formatDuration('12'), '—')
  assert.equal(spokenDuration(850), '850 milliseconds'); assert.equal(spokenDuration(2000), '2.0 seconds')
  assert.equal(spokenDuration(90_000), '1.5 minutes'); assert.equal(spokenDuration(null), 'not available')
})

test('estimate wording names the right tokens per part', () => {
  assert.equal(ESTIMATE_TITLE, "estimated from thinking tokens ÷ this model's output speed")
  assert.equal(estimateTitle('thinking'), ESTIMATE_TITLE)
  assert.equal(estimateTitle('answer'), "estimated from text tokens ÷ this model's output speed")
  assert.equal(estimateTitle('toolRequest'), "estimated from tool-use tokens ÷ this model's output speed")
})

test('cells: visible est. / partly est., a short spoken phrase, no title or badge', () => {
  assert.deepEqual(timeCell(2000, 'estimated'), { text: 'est. 2.0s', sr: '2.0 seconds, estimated', estimated: true })
  assert.deepEqual(timeCell(1500, 'measured'), { text: '1.5s', sr: `1.5 seconds, ${MEASURED}`, estimated: false })
  assert.deepEqual(timeCell(4000, 'mixed'), { text: 'partly est. 4.0s', sr: '4.0 seconds, partly estimated', estimated: true })
})

test('basis none, unknown basis or missing value renders "—"', () => {
  assert.equal(NONE, '—')
  for (const c of [timeCell(1000, 'none'), timeCell(1000, undefined), timeCell(1000, 'guess'), timeCell(null, 'estimated'), timeCell(undefined, 'measured')]) {
    assert.deepEqual(c, { text: NONE, sr: 'not available', estimated: false })
  }
})

test('header help states each part, the speed wording, mixed, measured and none', () => {
  const h = helpText(['thinking', 'answer', 'toolRequest'])
  assert.ok(h.includes(ESTIMATE_TITLE))
  assert.ok(h.includes("estimated from text tokens ÷ this model's output speed"))
  assert.ok(h.includes("estimated from tool-use tokens ÷ this model's output speed"))
  assert.ok(h.includes(DEFAULT_SPEED)); assert.match(h, /from N timed calls/)
  assert.ok(h.includes(MEASURED)); assert.match(h, /partly estimated/); assert.match(h, /—/)
  assert.doesNotMatch(helpText(['thinking']), /text tokens|tool-use tokens/)
  assert.ok(helpText(['thinking']).includes('A model whose estimated calls have no thinking tokens shows "—", not 0.'))
})

test('per-call detail lines carry the per-part wording and that call\'s speed basis', () => {
  const d = timingDetail({ output_timing: { thinking_ms: 3000, answer_ms: 800, tool_request_ms: 0, basis: 'estimated', speed_basis: 'default' } })
  assert.equal(d.length, 3)
  assert.equal(d[0], `thinking 3.0s: ${ESTIMATE_TITLE}; ${DEFAULT_SPEED}`)
  assert.match(d[1], /^answering 800ms: estimated from text tokens/)
  assert.match(d[2], /^tool request 0ms: estimated from tool-use tokens/)
  const m = timingDetail({ output_timing: { thinking_ms: 1, answer_ms: 1, tool_request_ms: 1, basis: 'estimated', speed_basis: 'measured_median', speed_samples: 7 } })
  assert.match(m[0], /from 7 timed calls$/)
  assert.match(timingDetail({ output_timing: { thinking_ms: 1, basis: 'estimated', speed_basis: 'measured_median', speed_samples: 1 } })[0], /from 1 timed call$/)
  assert.equal(timingDetail({ output_timing: { thinking_ms: 5, basis: 'measured' } })[0], `thinking 5ms: ${MEASURED}`)
  assert.match(timingDetail({ output_timing: { thinking_ms: 5, answer_ms: 5, basis: 'mixed', speed_basis: 'default' } })[0], /^thinking 5ms: partly estimated: /)
  assert.deepEqual(timingDetail({}), ['output timing: — (not reported by this core)'])
  assert.deepEqual(timingDetail({ output_timing: { basis: 'none' } }), ['output timing: — (no basis for an estimate)'])
})

test('a call from an old core (no output_timing) renders "—" in all three', () => {
  const t = callTiming({ n: 1, output_tokens: 500 })
  assert.equal(t.thinking.text, '—'); assert.equal(t.answer.text, '—'); assert.equal(t.toolRequest.text, '—')
  assert.equal(callTiming(null).thinking.text, '—')
})

test('a call with output_timing carries its basis to all three parts', () => {
  const t = callTiming({ output_timing: { thinking_ms: 3000, answer_ms: 800, tool_request_ms: 0, basis: 'estimated', speed_basis: 'default', speed_samples: 0 } })
  assert.equal(t.thinking.text, 'est. 3.0s'); assert.equal(t.answer.text, 'est. 800ms'); assert.equal(t.toolRequest.text, 'est. 0ms')
  const n = callTiming({ output_timing: { thinking_ms: null, answer_ms: null, tool_request_ms: null, basis: 'none' } })
  assert.equal(n.thinking.text, '—'); assert.equal(n.answer.text, '—')
})

test('model thinking: old-core rows render "—"; totals keep their basis', () => {
  assert.equal(modelThinking({ model: 'old', requests: 3 }).text, '—')
  assert.equal(modelThinking({ thinking_ms_total: 1200 }).text, '—')
  assert.equal(modelThinking({ thinking_ms_total: 90_000, thinking_basis: 'estimated' }).text, 'est. 1.5min')
  assert.equal(modelThinking({ thinking_ms_total: 1200, thinking_basis: 'mixed' }).text, 'partly est. 1.2s')
  assert.equal(modelThinking({ thinking_ms_total: 1200, thinking_basis: 'measured' }).text, '1.2s')
})

const fake = answers => {
  const urls = []
  const f = async url => {
    urls.push(url)
    const a = answers.shift() || { status: 200, body: { calls: [] } }
    return { ok: a.status === 200, status: a.status, json: async () => a.body }
  }
  return { f, urls }
}

test('the calls read carries clients=codex only for a Codex-only selection; none for all/none; unknown is (unknown)', async () => {
  assert.equal(callsBase('a b'), '/api/llm-usage/calls?span_id=a%20b')
  const cases = [
    [['codex'], '/api/llm-usage/calls?span_id=s1&clients=codex'],
    [[], '/api/llm-usage/calls?span_id=s1'],
    [null, '/api/llm-usage/calls?span_id=s1'],
    [[''], '/api/llm-usage/calls?span_id=s1&clients=(unknown)'],
  ]
  for (const [sel, want] of cases) {
    const { f, urls } = fake([])
    await readCalls(f, 's1', sel)
    assert.deepEqual(urls, [want])
  }
})

test('a 503 on the filtered calls read falls back to all clients and says so', async () => {
  const { f, urls } = fake([{ status: 503, body: {} }, { status: 200, body: { calls: [{ n: 1 }] } }])
  const r = await readCalls(f, 's1', ['codex'])
  assert.equal(urls.length, 2); assert.equal(r.fellBack, true); assert.equal(r.ok, true)
  const st = callsState(null, 's1', 'codex', r)
  assert.equal(st.q, 'codex'); assert.equal(st.span, 's1'); assert.deepEqual(st.v, { calls: [{ n: 1 }] })
  assert.equal(st.note, 'client filter unavailable, showing all clients'); assert.equal(st.fellBack, true)
  // the shown data is not filtered: no scope line, only the note
  assert.equal(callsView(st, 's1', 'codex', ['codex']).scope, null)
})

const rowsA = { calls: [{ n: 1 }] }

test('calls state is keyed by span and selection', () => {
  const a = callsState(null, 'A', '', { ok: true, data: rowsA })
  // switching span, unfiltered failure: none of the previous span's rows
  const b = callsState(a, 'B', '', { ok: false })
  assert.equal(b.v, null); assert.equal(b.span, 'B'); assert.match(b.note, /could not load/i)
  // a state for another span is never shown, even before the new read answers
  assert.equal(callsView(a, 'B', '', []).rows.length, 0)
  assert.equal(callsView(a, 'A', 'codex', ['codex']).rows.length, 0)
  // same scope, failed refresh: rows kept, a visible stale note
  const same = callsState(a, 'A', '', { ok: false })
  assert.equal(same.v, rowsA); assert.equal(same.note, STALE)
  assert.equal(STALE, 'could not refresh; showing the last load')
  // filtered failure: no rows and a note, even for the same scope
  const fa = callsState(callsState(null, 'A', 'codex', { ok: true, data: rowsA }), 'A', 'codex', { ok: false })
  assert.equal(fa.v, null); assert.match(fa.note, /selected clients/)
  // a later success clears the note
  assert.equal(callsState(same, 'A', '', { ok: true, data: rowsA }).note, '')
})

test('view: scope line only when the shown data is filtered; note visible with rows', () => {
  const ok = callsState(null, 'A', 'codex', { ok: true, data: rowsA })
  const v = callsView(ok, 'A', 'codex', ['codex'])
  assert.equal(v.scope.title, 'Codex only'); assert.equal(v.rows.length, 1); assert.equal(v.note, '')
  const stale = callsView(callsState(callsState(null, 'A', '', { ok: true, data: rowsA }), 'A', '', { ok: false }), 'A', '', [])
  assert.equal(stale.rows.length, 1); assert.equal(stale.note, STALE)
  assert.equal(callsView(null, 'A', '', []).loaded, false)
})

test('empty text is neutral unless a read succeeded', () => {
  assert.equal(callsEmptyText({ loaded: false, note: '', scope: null }), 'No calls to show')
  assert.equal(callsEmptyText({ loaded: true, note: 'Could not load figures for the selected clients.', scope: { title: 'x' } }), 'No calls to show')
  assert.equal(callsEmptyText({ loaded: true, note: '', scope: { title: 'x' } }), 'No LLM calls from the selected clients in this run')
  assert.equal(callsEmptyText({ loaded: true, note: '', scope: null }), 'No LLM calls recorded for this run')
  assert.equal(callsEmptyText({ loaded: true, note: 'client filter unavailable, showing all clients', scope: null }), 'No calls to show')
})

test('the per-call panel closes when the scope changes', () => {
  assert.equal(nextOpen(3, 'A|', 'A|'), 3)
  assert.equal(nextOpen(3, 'A|', 'B|'), null)
  assert.equal(nextOpen(3, 'A|', 'A|codex'), null)
})

test('scope line only for a real selection', () => {
  assert.equal(callsScope([]), null); assert.equal(callsScope(null), null)
  assert.deepEqual(callsScope(['codex']), { title: 'Codex only', note: 'Filtered by client: this call list and its totals. Other figures on this page show all clients.' })
})
