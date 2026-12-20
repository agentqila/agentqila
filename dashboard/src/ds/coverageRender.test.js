// Enforcement coverage page, server-rendered for every state: loading, error with retry, switched off (no retry), denied, empty, the table
// (below target, meets, no traffic, bypass not measured), the headline tiles, the detail with its breakdown and target editor.
// Review Focus 2: no traffic is never rendered as 0% or 100%, an unmeasured bypass never as a zero. Accessibility: a captioned table with
// scoped headers, labelled inputs, the sparkline an img with a sentence, status as words.
import test from 'node:test'
import assert from 'node:assert/strict'
import { renderEntry, P, text } from './ssrHarness.js'

const G = (key, over = {}) => ({ key, name: key.toUpperCase(), status: 'meets', calls: 100, governed: 97, coverage_pct: 97, attested_pct: 90, week_over_week: 1.5,
  bypass: { measured: true, count: 2, note: null }, degraded: 1, unsigned: 0, unknown: 0,
  breakdown: { by_kind: { bypass: 2, degraded: 1, unsigned: 0, unknown: 0 }, by_label: { bypass: { 'bypass:api.example/v1:fw': 2 } } },
  series: [{ day: '2026-11-20', coverage_pct: 96 }, { day: '2026-11-21', coverage_pct: 97 }, { day: '2026-11-22', coverage_pct: 98 }],
  target: null, ...over })
const NO_TRAFFIC = G('quiet', { status: 'no_traffic', calls: 0, governed: 0, coverage_pct: null, attested_pct: null, week_over_week: null, degraded: 0, series: [],
  bypass: { measured: false, count: null, note: 'not measured: no egress tripwire report for this application' }, breakdown: { by_kind: { bypass: null, degraded: 0, unsigned: 0, unknown: 0 }, by_label: {} } })
const APPS = [G('good'), G('leaky', { status: 'below', coverage_pct: 62, governed: 62, target: { target_pct: 95, min_calls: 10, window_days: 3, margin_pct: 2, alerts_on: true } }), NO_TRAFFIC]
const LIMITS = 'Coverage measures what governance can see: a bypass is counted only where the egress tripwire reports it.'

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { CoverageView, DetailView, TargetEditor, FailureNotice } from ${P('pages', 'Coverage.jsx')}
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const { APPS, NO_TRAFFIC, LIMITS } = JSON.parse(${JSON.stringify(JSON.stringify({ APPS, NO_TRAFFIC, LIMITS }))})
const base = { overall: APPS[0], apps: APPS, limits: LIMITS, error: null, loading: false, days: 30, onDays: noop, onRetry: noop }
const L = over => R(<CoverageView {...base} {...over} />)
const D = over => R(<DetailView group={APPS[1]} limits={LIMITS} error={null} loading={false} days={30} onDays={noop} onRetry={noop} appKey="leaky" editor={<TargetEditor appKey="leaky" group={APPS[1]} busy={false} message={null} onSave={noop} onClear={noop} />} {...over} />)
console.log('@@' + JSON.stringify({
  loading: L({ loading: true, overall: null, apps: null }),
  failed: L({ error: { status: 503, data: { error: 'coverage_unavailable' } }, overall: null, apps: null }),
  disabled: L({ error: { status: 404, data: { error: 'coverage_disabled' } }, overall: null, apps: null }),
  denied: L({ error: { status: 403, data: {} }, overall: null, apps: null }),
  empty: L({ apps: [], overall: NO_TRAFFIC }),
  proxyNote: L({ apps: [], overall: NO_TRAFFIC, proxyRuns: 858 }),
  list: L({}),
  quietOnly: L({ apps: [NO_TRAFFIC], overall: NO_TRAFFIC }),
  detail: D({}),
  detailQuiet: D({ group: NO_TRAFFIC, appKey: 'quiet', editor: null }),
  detailLoading: D({ group: null, loading: true, editor: null }),
  detailMissing: D({ group: null, error: { status: 404, data: { error: 'application_not_found' } }, editor: null }),
  editorMsg: R(<TargetEditor appKey="leaky" group={APPS[1]} busy={false} message={{ tone: 'error', text: 'Target is out of range' }} onSave={noop} onClear={noop} />),
  editorNew: R(<TargetEditor appKey="good" group={APPS[0]} busy={false} message={null} onSave={noop} onClear={noop} />),
  notice: R(<FailureNotice status={503} data={{}} onRetry={noop} />),
}))
`

test('render: every state of the Coverage page and its detail', async () => {
  const h = await renderEntry(ENTRY)
  // loading, errors, switched off, denied, empty
  assert.match(h.loading, /aria-busy="true"/)
  assert.doesNotMatch(h.loading, /coverage-table|coverage-tiles/)
  assert.match(h.failed, /data-testid="coverage-failure"/)
  assert.match(h.failed, /data-testid="coverage-retry"/)
  assert.match(text(h.failed), /Coverage could not be loaded/)
  assert.match(h.disabled, /data-kind="disabled"/)
  assert.match(text(h.disabled), /Enforcement coverage is switched off/)
  assert.doesNotMatch(h.disabled, /coverage-retry/)
  assert.match(h.denied, /data-kind="denied"/)
  assert.match(h.empty, /data-testid="coverage-empty"/)
  // proxy runs: a count with the reason, never a percentage; absent when the page is given none
  assert.match(text(h.proxyNote), /858 runs/); assert.match(text(h.proxyNote), /governed by construction/); assert.match(text(h.proxyNote), /not counted as a percentage/)
  assert.doesNotMatch(h.empty, /coverage-proxy-note/)
  assert.match(text(h.empty), /No applications yet/)
  // the table: worst first, statuses as words, captioned with scoped headers
  assert.match(h.list, /<caption class="sr-only">Enforcement coverage per application, lowest first<\/caption>/)
  assert.ok((h.list.match(/<th scope="col"/g) || []).length === 6)
  const order = [...h.list.matchAll(/data-testid="coverage-row-([a-z]+)"/g)].map(m => m[1])
  assert.deepEqual(order, ['leaky', 'good', 'quiet'])
  const t = text(h.list)
  assert.match(t, /LEAKY 62\.0% Below target/)
  assert.match(t, /GOOD 97\.0% Meets target/)
  // honesty: no traffic is words, never 0% or 100%; an unmeasured bypass is "Not measured", never 0
  assert.match(t, /QUIET No traffic No traffic 0 Not measured/)
  assert.doesNotMatch(text(h.quietOnly), /\b100(\.0)?%/)
  assert.match(text(h.quietOnly), /No model calls recorded in this window/)
  assert.match(text(h.quietOnly), /Not measured/)
  // links go to the detail of the application, the limits sentence is always shown
  assert.match(h.list, /href="\/governance\/coverage\/leaky"/)
  assert.match(text(h.list), /Coverage measures what governance can see/)
  // the window is a labelled select, not typed
  assert.match(h.list, /<select[^>]*data-testid="coverage-days"/)
  assert.match(text(h.list), /Window/)
  // the sparkline is an image with a sentence; a short series says there is not enough
  assert.match(h.list, /<svg role="img" aria-label="3 days with calls, from 96\.0% on 2026-11-20 to 98\.0% on 2026-11-22\."/)
  assert.match(h.list, /Not enough days with calls for a trend\./)
  // detail
  assert.match(text(h.detail), /LEAKY|leaky/)
  assert.match(h.detail, /data-testid="detail-pct"[^>]*>62\.0%/)
  assert.match(text(h.detail), /Target 95% · alerts on/)
  assert.match(h.detail, /data-testid="breakdown-bypass"[^>]*>2</)
  assert.match(text(h.detail), /bypass:api\.example\/v1:fw/)
  assert.match(text(h.detail), /Autowire guide \(docs\/autowire\.md\)/)
  assert.match(h.detail, /data-testid="coverage-back"/)
  assert.match(h.detailQuiet, /data-testid="breakdown-bypass"[^>]*>Not measured</)
  assert.match(text(h.detailQuiet), /not measured: no egress tripwire report/)
  assert.doesNotMatch(text(h.detailQuiet), /\b100(\.0)?%/)
  assert.match(h.detailLoading, /aria-busy="true"/)
  assert.match(h.detailMissing, /data-kind="missing"/)
  // target editor: every input labelled, alerts off by default, remove only where a target exists, refusal shown in words
  for (const k of ['target_pct', 'min_calls', 'window_days', 'margin_pct']) assert.match(h.editorNew, new RegExp(`data-testid="target-${k}"`))
  assert.doesNotMatch(h.editorNew, /target-clear/)
  assert.doesNotMatch(h.editorNew, /data-testid="target-alerts"[^>]*checked/)
  assert.match(h.editorMsg, /data-testid="target-clear"/)
  assert.match(h.editorMsg, /data-testid="target-alerts"[^>]*checked/)
  assert.match(text(h.editorMsg), /Target is out of range/)
  assert.match(text(h.editorNew), /Alerts stay off until you switch them on/)
  assert.match(h.notice, /data-testid="coverage-retry"/)
})
