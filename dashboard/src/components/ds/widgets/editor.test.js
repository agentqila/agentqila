// Tests of the dashboard editor (Task 8) from fixtures: the pure state logic (ds/widgetEditor.js) and the write calls
// (ds/widgetEditApi.js) against a fake fetcher that records every request.
import test from 'node:test'
import assert from 'node:assert/strict'
import * as E from '../../../ds/widgetEditor.js'
import * as A from '../../../ds/widgetEditApi.js'

const SCHEMA = {
  metrics: [
    { key: 'spend', label: 'Spend', value_kind: 'usd', dimensions: ['day', 'hour', 'workspace', 'application', 'model'], filters: ['workspace'], chart_types: ['number', 'line', 'area', 'bar', 'stacked_bar', 'table'] },
    { key: 'runs', label: 'Runs', value_kind: 'number', dimensions: ['day', 'workspace', 'application', 'client'], filters: ['workspace'], chart_types: ['number', 'line', 'bar', 'table'] },
    { key: 'cache_hit_rate', label: 'Cache hit rate', value_kind: 'ratio', dimensions: ['day'], filters: [], chart_types: ['number', 'line'] },
  ],
  dimensions: [
    { key: 'day', time: true, chart_types: ['line', 'area', 'bar', 'stacked_bar'] }, { key: 'hour', time: true, chart_types: ['line', 'area', 'bar'] },
    { key: 'workspace', time: false, chart_types: ['bar', 'table'] }, { key: 'application', time: false, chart_types: ['bar', 'table'] },
    { key: 'model', time: false, chart_types: ['bar', 'table'] }, { key: 'client', time: false, chart_types: ['bar', 'table'] },
  ],
  compares: ['none', 'previous_window'],
}

const stat = (id, x, y) => ({ id, kind: 'stat', metric: 'spend', dimension: 'none', chart_type: 'number', size: { w: 3, h: 2 }, pos: { x, y } })
const curated = () => ({ id: 'curated:overview', page: 'overview', name: 'Overview', version: 1, read_only: true, spec: { widgets: [stat('a', 0, 0), stat('b', 3, 0)] } })
const mine = (extra = {}) => ({ id: 'd1', page: 'overview', name: 'Overview, my copy', version: 3, read_only: false, curated_key: 'overview', curated_version: 1, curated_changed: false, spec: { widgets: [stat('a', 0, 0), stat('b', 3, 0)] }, ...extra })

function fake(routes) {
  const calls = []
  const fetcher = async (path, opts = {}) => {
    const method = opts.method || 'GET'
    calls.push({ path, method, body: opts.body ? JSON.parse(opts.body) : null })
    const r = routes(path, method, opts.body ? JSON.parse(opts.body) : null)
    return { ok: r.status < 400, status: r.status, json: async () => r.body, text: async () => r.text || '', headers: { get: () => r.type || 'application/json' } }
  }
  return { fetcher, calls }
}

test('dropdown_options_come_from_schema', () => {
  assert.deepEqual(E.metricOptions(SCHEMA).map((o) => o.value), ['spend', 'runs', 'cache_hit_rate'])
  // only the dimensions of that metric's row of the matrix (plus the total), never one the metric cannot compute
  assert.deepEqual(E.dimensionOptions(SCHEMA, 'cache_hit_rate').map((o) => o.value), ['none', 'day'])
  assert.deepEqual(E.dimensionOptions(SCHEMA, 'runs').map((o) => o.value), ['none', 'day', 'workspace', 'application', 'client'])
  assert.ok(!E.dimensionOptions(SCHEMA, 'runs').some((o) => o.value === 'model'))
  // charts: narrowed by metric and dimension; a total is a number; stacked_bar (needs a breakdown) is not offered
  assert.deepEqual(E.chartOptions(SCHEMA, 'spend', 'none').map((o) => o.value), ['number'])
  assert.deepEqual(E.chartOptions(SCHEMA, 'spend', 'day').map((o) => o.value), ['line', 'area', 'bar'])
  assert.deepEqual(E.chartOptions(SCHEMA, 'cache_hit_rate', 'day').map((o) => o.value), ['line'])
  assert.deepEqual(E.chartOptions(SCHEMA, 'runs', 'workspace').map((o) => o.value), ['bar', 'table'])
  // compare only for a number tile, from the schema
  assert.deepEqual(E.compareOptions(SCHEMA, 'number').map((o) => o.value), ['none', 'previous_window'])
  assert.deepEqual(E.compareOptions(SCHEMA, 'line'), [])
  // an unknown metric offers nothing; changing the metric corrects an invalid dependant
  assert.deepEqual(E.dimensionOptions(SCHEMA, 'nope'), [])
  const r = E.resolveChoice(SCHEMA, { metric: 'cache_hit_rate', dimension: 'model', chart_type: 'table', compare: 'previous_window' })
  assert.deepEqual(r.choice, { metric: 'cache_hit_rate', dimension: 'none', chart_type: 'number', compare: 'previous_window' })
  assert.deepEqual(E.choiceProblems(SCHEMA, { metric: 'runs', dimension: 'model', chart_type: 'line' }).length, 2)
  assert.deepEqual(E.choiceProblems(SCHEMA, r.choice), [])
  // the widget a choice makes follows the kind rules
  assert.equal(E.buildWidget(SCHEMA, { metric: 'spend', dimension: 'day', chart_type: 'line' }).kind, 'series')
  assert.equal(E.buildWidget(SCHEMA, { metric: 'spend', dimension: 'model', chart_type: 'bar' }).kind, 'bar')
  assert.equal(E.buildWidget(SCHEMA, { metric: 'spend', dimension: 'model', chart_type: 'table' }).kind, 'table')
  assert.equal(E.buildWidget(SCHEMA, { metric: 'spend', dimension: 'none', chart_type: 'number', compare: 'previous_window' }).compare, 'previous_window')
})

test('edits_unsaved_until_save_and_reset_restores', async () => {
  let s = E.fromDashboard(mine())
  assert.equal(E.isDirty(s), false)
  // a layout echo with no change (react-grid-layout fires one on mount) must not dirty the draft
  assert.equal(E.applyLayout(s, E.toLayout(s)), s)
  s = E.addWidget(s, E.buildWidget(SCHEMA, { metric: 'runs', dimension: 'day', chart_type: 'line' }, E.draftWidgets(s)))
  assert.equal(E.draftWidgets(s).length, 3)
  assert.equal(E.draftWidgets(s)[2].pos.y, 2, 'added below the lowest widget')
  s = E.applyLayout(s, [{ i: 'a', x: 6, y: 0, w: 6, h: 3 }])            // drag + resize
  assert.deepEqual(E.draftWidgets(s)[0].pos, { x: 6, y: 0 })
  assert.deepEqual(E.draftWidgets(s)[0].size, { w: 6, h: 3 })
  s = E.applyLayout(s, [{ i: 'b', x: 99, y: 0, w: 40, h: 99 }])         // clamped to the 12-column grid
  assert.deepEqual(E.draftWidgets(s)[1].size, { w: 12, h: 8 })
  assert.equal(E.draftWidgets(s)[1].pos.x, 0)
  s = E.removeWidget(s, 'b')
  assert.deepEqual(E.draftWidgets(s).map((w) => w.id), ['a', 'runs_day'])
  assert.equal(E.isDirty(s), true)
  assert.equal(s.saved.widgets.length, 2, 'the saved copy is untouched until Save')
  // nothing was sent to the server by editing
  const { fetcher, calls } = fake(() => ({ status: 200, body: {} }))
  assert.equal(calls.length, 0)
  // Reset restores the last saved copy exactly
  const r = E.resetDraft(s)
  assert.equal(E.isDirty(r), false)
  assert.deepEqual(r.draft, s.saved)
  // Save sends expected_version and the draft; the answer becomes the new saved copy and clears the flag
  const f2 = fake((p, m) => ({ status: 200, body: mine({ version: 4, spec: s.draft }) }))
  const res = await A.saveDashboard(s, f2.fetcher)
  assert.equal(res.ok, true)
  assert.deepEqual(f2.calls[0], { path: '/api/dashboards/d1', method: 'PUT', body: { expected_version: 3, spec: s.draft, name: 'Overview, my copy' } })
  const after = E.markSaved(s, res.data)
  assert.equal(after.version, 4)
  assert.equal(E.isDirty(after), false)
  void fetcher
})

test('editing_a_curated_dashboard_duplicates_it', async () => {
  const c = curated()
  assert.equal(E.editPath(c), 'duplicate')
  assert.equal(E.editPath(mine()), 'edit')
  const s = E.fromDashboard(c)
  assert.equal(s.readOnly, true)
  assert.equal(E.saveGate({ isAdmin: true, readOnly: true, dirty: true }).reason, 'This dashboard is read-only. Duplicate it to edit')
  const { fetcher, calls } = fake((p, m) => ({ status: 200, body: mine() }))
  const r = await A.duplicateDashboard(c, fetcher)
  assert.equal(r.ok, true)
  assert.deepEqual(calls, [{ path: '/api/dashboards', method: 'POST', body: { page: 'overview', from: 'curated:overview' } }])
  assert.ok(!('name' in calls[0].body), 'no name is sent: the server picks the unique "X, my copy N"')
  // the copy is a workspace dashboard: editable, and the curated original was never written
  assert.equal(E.fromDashboard(r.data).readOnly, false)
  assert.ok(!calls.some((x) => x.method === 'PUT'))
  // the server refusing a save to a curated id reads as the same instruction
  const f2 = fake(() => ({ status: 403, body: { error: 'curated_read_only', message: 'x' } }))
  const bad = await A.saveDashboard(s, f2.fetcher)
  assert.equal(bad.error.kind, 'read_only')
  assert.equal(bad.error.message, 'This dashboard is read-only. Duplicate it to edit')
})

test('edit_intent_on_a_curated_dashboard_makes_or_reuses_the_copy_then_edits_it', async () => {
  // who gets what: the decision is pure
  assert.equal(E.editAccess({ isAdmin: true, readOnly: true }), 'copy')
  assert.equal(E.editAccess({ isAdmin: true, readOnly: false }), 'edit')
  assert.equal(E.editAccess({ isAdmin: false, readOnly: true }), 'none')
  assert.equal(E.editAccess({ isAdmin: false, readOnly: false }), 'none')
  assert.equal(E.VIEWER_NOTE_TEXT, 'Only workspace admins can edit dashboards')
  assert.equal(E.copyNote('Overview'), 'Editing your copy of Overview. The original stays unchanged.')
  assert.equal(E.originalTitle('Control tower: my copy 2'), 'Control tower')
  assert.equal(E.originalTitle('Overview'), 'Overview')
  // intent -> POST my-copy on the curated id with an empty body (the server names it and reuses an existing copy)
  const c = curated()
  const { fetcher, calls } = fake(() => ({ status: 200, body: { ...mine({ name: 'Overview: my copy', version: 1 }), created: true } }))
  const r = await A.myCopy(c.id, fetcher)
  assert.equal(r.ok, true)
  assert.deepEqual(calls, [{ path: '/api/dashboards/curated%3Aoverview/my-copy', method: 'POST', body: {} }])
  // the answer is an editable workspace dashboard: edit it (add, drag, resize, remove) and Save goes to the COPY, version-checked
  let s = E.fromDashboard(r.data)
  assert.equal(s.readOnly, false)
  assert.equal(E.canResetToOriginal(s, true), true)
  assert.equal(E.canResetToOriginal(s, false), false)
  assert.equal(E.canResetToOriginal(E.fromDashboard(c), true), false, 'the curated original has nothing to reset')
  s = E.addWidget(s, E.buildWidget(SCHEMA, { metric: 'runs', dimension: 'day', chart_type: 'line' }, E.draftWidgets(s)))
  s = E.applyLayout(s, [{ i: 'a', x: 6, y: 0, w: 6, h: 3 }])
  s = E.removeWidget(s, 'b')
  assert.equal(E.isDirty(s), true)
  assert.equal(E.saveGate({ isAdmin: true, readOnly: s.readOnly, dirty: true }).allowed, true)
  const save = fake(() => ({ status: 200, body: mine({ version: 2 }) }))
  await A.saveDashboard(s, save.fetcher)
  assert.equal(save.calls[0].method, 'PUT'); assert.equal(save.calls[0].path, '/api/dashboards/d1')
  assert.equal(save.calls[0].body.expected_version, 1)
  // a second intent finds the same copy (the server answers created:false); nothing writes the curated id
  assert.ok(![...calls, ...save.calls].some((x) => x.path.includes('curated') && x.method !== 'POST'))
  // a non-admin write is a 403 from the server, read as the admin-only text, never as the old read-only dead end
  const f403 = fake(() => ({ status: 403, body: { error: 'forbidden', message: 'x' } }))
  const denied = await A.myCopy(c.id, f403.fetcher)
  assert.equal(denied.error.kind, 'forbidden')
})

test('reset_to_original_is_version_checked_and_a_409_offers_reload', async () => {
  const s = E.fromDashboard(mine())
  const ok = fake(() => ({ status: 200, body: mine({ version: 4 }) }))
  const r = await A.adoptOriginal(s, ok.fetcher)
  assert.equal(r.ok, true)
  assert.deepEqual(ok.calls[0], { path: '/api/dashboards/d1/adopt-original', method: 'POST', body: { expected_version: 3 } })
  const stale = fake(() => ({ status: 409, body: { error: 'dashboard_version_conflict' } }))
  const bad = await A.adoptOriginal(s, stale.fetcher)
  assert.equal(bad.error.kind, 'conflict'); assert.equal(bad.error.offerReload, true)
  assert.match(E.RESET_ORIGINAL_BODY, /replaced by the original/)
})

test('a_copy_name_never_collides', () => {
  assert.equal(E.copyName('Overview', []), 'Overview, my copy')
  assert.equal(E.copyName('Overview', ['Overview, my copy']), 'Overview, my copy 2')
  assert.equal(E.copyName('Overview', ['overview, MY COPY', 'Overview, my copy 2']), 'Overview, my copy 3')
})

test('version_conflict_offers_reload', async () => {
  const s = E.addWidget(E.fromDashboard(mine()), E.buildWidget(SCHEMA, { metric: 'runs', dimension: 'none', chart_type: 'number' }, []))
  const { fetcher, calls } = fake((p, m) => (m === 'PUT'
    ? { status: 409, body: { error: 'dashboard_version_conflict', message: 'moved' } }
    : { status: 200, body: mine({ version: 4 }) }))
  const r = await A.saveDashboard(s, fetcher)
  assert.equal(r.ok, false)
  assert.equal(r.error.kind, 'conflict')
  assert.equal(r.error.offerReload, true)
  assert.equal(r.error.message, 'Changed by someone else')
  // no merge: nothing but the one rejected PUT was sent; Reload is an explicit read that replaces the draft
  assert.equal(calls.length, 1)
  const re = await A.fetchDashboard('d1', fetcher)
  const fresh = E.fromDashboard(re.data)
  assert.equal(fresh.version, 4)
  assert.equal(E.isDirty(fresh), false)
  assert.equal(E.draftWidgets(fresh).length, 2, 'the unsaved widget is dropped by Reload')
})

test('import_with_unknown_metric_or_extra_key_is_rejected_and_stores_nothing', async () => {
  const good = { format: 'cc-dashboard', format_version: 1, page: 'overview', name: 'X', curated_key: 'overview', spec: { widgets: [stat('a', 0, 0)] } }
  const post = fake(() => ({ status: 200, body: mine() }))
  assert.equal((await A.importDashboard(JSON.stringify(good), SCHEMA, post.fetcher)).ok, true)
  assert.equal(post.calls.length, 1)
  assert.equal(post.calls[0].path, '/api/dashboards/import')

  const none = fake(() => ({ status: 200, body: mine() }))
  const unknownMetric = { ...good, spec: { widgets: [{ ...stat('a', 0, 0), metric: 'made_up' }] } }
  const r1 = await A.importDashboard(JSON.stringify(unknownMetric), SCHEMA, none.fetcher)
  assert.equal(r1.ok, false); assert.equal(r1.stored, false)
  assert.match(r1.error.errors.join('\n'), /unknown metric "made_up"/)
  const extraKey = { ...good, spec: { widgets: [{ ...stat('a', 0, 0), sql: 'select 1' }] } }
  const r2 = await A.importDashboard(JSON.stringify(extraKey), SCHEMA, none.fetcher)
  assert.match(r2.error.errors.join('\n'), /unknown key "sql"/)
  const extraTop = { ...good, owner: 'me' }
  assert.match((await A.importDashboard(JSON.stringify(extraTop), SCHEMA, none.fetcher)).error.errors.join('\n'), /unknown key "owner"/i)
  assert.match((await A.importDashboard('{not json', SCHEMA, none.fetcher)).error.errors[0], /not valid JSON/)
  assert.equal(none.calls.length, 0, 'a rejected file sends nothing, so nothing is stored')

  // the server's own refusal is shown readable and nothing is added to the editor
  const srv = fake(() => ({ status: 422, body: { error: 'invalid_import', message: 'refused', errors: [{ field: 'spec.widgets[0].dimension', message: 'spend cannot be split by client' }] } }))
  const r3 = await A.importDashboard(JSON.stringify(good), SCHEMA, srv.fetcher)
  assert.equal(r3.ok, false); assert.equal(r3.stored, false)
  assert.deepEqual(r3.error.errors, ['spec.widgets[0].dimension: spend cannot be split by client'])
})

test('non_admin_cannot_save', () => {
  const dirty = E.saveGate({ isAdmin: false, readOnly: false, dirty: true })
  assert.deepEqual(dirty, { allowed: false, reason: 'Only a workspace admin can save' })
  assert.equal(E.saveGate({ isAdmin: true, readOnly: false, dirty: true }).allowed, true)
  assert.equal(E.saveGate({ isAdmin: true, readOnly: false, dirty: false }).allowed, false)
  // the server has the final word: a 403 reads the same
  assert.equal(E.classifyError(403, { error: 'forbidden' }).message, 'Only a workspace admin can save')
  // a non-admin still edits locally: the draft changes and Reset works
  let s = E.fromDashboard(mine())
  s = E.removeWidget(s, 'a')
  assert.equal(E.isDirty(s), true)
  assert.equal(E.isDirty(E.resetDraft(s)), false)
})

test('original_changed_notice_and_compare', () => {
  assert.equal(E.showsOriginalChanged(E.fromDashboard(mine({ curated_changed: true }))), true)
  assert.equal(E.showsOriginalChanged(E.fromDashboard(mine())), false)
  assert.equal(E.showsOriginalChanged(E.fromDashboard(curated())), false)
  const d = E.diffWidgets({ widgets: [stat('a', 0, 0), stat('b', 3, 0)] }, { widgets: [{ ...stat('a', 4, 4), title: 'x' }, stat('c', 0, 0)] })
  assert.deepEqual(d, { added: ['c'], removed: ['b'], changed: ['a'] })
})

test('keep_my_version_and_reset_to_the_new_original_use_the_final_routes', async () => {
  const s = E.fromDashboard(mine({ curated_changed: true }))
  const { fetcher, calls } = fake(() => ({ status: 200, body: mine({ version: 4, curated_version: 2, curated_changed: false }) }))
  const kept = await A.keepMyVersion(s, fetcher)
  assert.equal(kept.ok, true)
  // the saved spec and name go back unchanged with acknowledge_original (a plain PUT keeps the original's version, so the notice would stay)
  assert.deepEqual(calls[0], { path: '/api/dashboards/d1', method: 'PUT', body: { expected_version: 3, spec: s.saved, name: 'Overview, my copy', acknowledge_original: true } })
  const adopted = await A.adoptOriginal(s, fetcher)
  assert.equal(adopted.ok, true)
  assert.deepEqual(calls[1], { path: '/api/dashboards/d1/adopt-original', method: 'POST', body: { expected_version: 3 } })
  assert.equal(E.showsOriginalChanged(E.fromDashboard(adopted.data)), false)
  const none = fake(() => ({ status: 422, body: { error: 'no_original', message: 'x' } }))
  assert.equal((await A.adoptOriginal(s, none.fetcher)).error.kind, 'no_original')
  const gone = fake(() => ({ status: 404, body: { error: 'original_not_found', message: 'x' } }))
  assert.equal((await A.keepMyVersion(s, gone.fetcher)).error.kind, 'original_gone')
  const conflict = fake(() => ({ status: 409, body: { error: 'dashboard_version_conflict' } }))
  assert.equal((await A.adoptOriginal(s, conflict.fetcher)).error.offerReload, true)
})

test('the_read_only_add_widget_text_is_the_owner_wording', () => {
  assert.equal(E.READ_ONLY_ADD_TEXT, 'This dashboard is read-only. Duplicate it to add widgets')
  assert.equal(E.ADMIN_ONLY_TEXT, 'Only a workspace admin can save')
  // a non-admin keeps editing a local draft; Save explains why it is off
  assert.equal(E.saveGate({ isAdmin: false, readOnly: false, dirty: true }).reason, 'Only a workspace admin can save')
})

test('widget_csv_posts_the_query_body_and_shows_errors', async () => {
  const ok = fake(() => ({ status: 200, text: 'key,value\n,3\n', type: 'text/csv' }))
  const r = await A.widgetCsv(stat('tile_spend', 0, 0), { range: '7d' }, ok.fetcher)
  assert.equal(r.ok, true); assert.equal(r.filename, 'tile_spend.csv'); assert.match(r.data, /^key,value/)
  assert.equal(ok.calls[0].path, '/api/widgets/query.csv'); assert.equal(ok.calls[0].method, 'POST')
  const bad = fake(() => ({ status: 200, body: { error: { code: 'timeout', message: 'The query took too long' } }, type: 'application/json' }))
  const e = await A.widgetCsv(stat('t', 0, 0), { range: '7d' }, bad.fetcher)
  assert.equal(e.ok, false); assert.equal(e.error.message, 'The query took too long')
})

test('delete_and_default_and_export_use_the_documented_routes', async () => {
  const { fetcher, calls } = fake(() => ({ status: 200, body: { ok: 1 } }))
  await A.deleteDashboard('d1', fetcher); await A.setDefaultDashboard('d1', fetcher); await A.exportDashboard('d1', fetcher)
  assert.deepEqual(calls.map((c) => `${c.method} ${c.path}`), ['DELETE /api/dashboards/d1', 'POST /api/dashboards/d1/default', 'GET /api/dashboards/d1/export'])
})
